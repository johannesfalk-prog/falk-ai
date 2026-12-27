import os
import re
import time
import logging
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Tuple, List

import requests
from flask import Flask, request, jsonify, Response
from flask_cors import CORS
from supabase import create_client, Client

from safety_guardrails import evaluate_safety_and_crisis
from state_machine import FalkStateMachine
from prompt_builder import build_falk_system_prompt, COMPASS_SESSIONS, analyze_breakthrough_state
from gate_checker import validate_response_against_gates
from exercise_library import FALK_15_EXERCISE_CARDS, get_library_cards
from b2b_extensions import (
    B2B_COMPASSES,
    get_b2b_compasses,
    aggregate_b2b_compass_data,
    recommend_b2b_exercises,
)
from dotenv import load_dotenv
from pdf_exporter import generate_session_pdf_html
from vector_memory import (
    DEVELOPMENT_AREAS,
    LIFE_DIMENSIONS,
    classify_memory_content,
    retrieve_rag_memories,
    store_memory_vector,
)

load_dotenv()
logging.basicConfig(level=logging.INFO)
app = Flask(__name__)
CORS(
    app,
    resources={
        r"/api/*": {
            "origins": [
                "https://falk-frontend.vercel.app",
                "https://ai.wayjs.com",
                r"^https://falk-frontend-[a-zA-Z0-9-]+\.vercel\.app$",
                "http://localhost:3000",
                "http://127.0.0.1:3000",
            ]
        }
    },
    supports_credentials=True,
)

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "").strip()
SUPABASE_KEY = SUPABASE_SERVICE_ROLE_KEY or SUPABASE_ANON_KEY

supabase: Optional[Client] = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        logging.info("Supabase ansluten i app.py")
    except Exception as e:
        logging.error(f"Supabase-anslutningsfel: {e}")

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
FALK_PRIMARY_MODEL = os.getenv("FALK_PRIMARY_MODEL", "gpt-6-luna").strip() or "gpt-6-luna"
FALK_GROQ_MODEL = os.getenv("FALK_GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"

state_machine = FalkStateMachine()

# Fallback in-memory spärr endast om Supabase RPC tillfälligt ej når fram
_FALLBACK_GUEST_STORE: Dict[str, List[float]] = {}

FOCUS_KEY_MAP = {
    "självförtroende": "sjalvfortroende",
    "sjalvfortroende": "sjalvfortroende",
    "stresshantering": "stresshantering",
    "handlingskraft": "handlingskraft",
    "gränssättning": "granssattning",
    "granssattning": "granssattning",
    "motivation": "motivation",
}


def _normalize_focus_sliders(raw_focus: Any) -> Dict[str, int]:
    normalized = {
        "sjalvfortroende": 0,
        "stresshantering": 0,
        "handlingskraft": 0,
        "granssattning": 0,
        "motivation": 0,
    }
    if not isinstance(raw_focus, dict):
        return normalized
    for k, v in raw_focus.items():
        clean_k = FOCUS_KEY_MAP.get(str(k).strip().lower())
        if clean_k:
            try:
                normalized[clean_k] = max(0, min(100, int(float(v))))
            except (ValueError, TypeError):
                normalized[clean_k] = 0
    return normalized


def _resolve_auth_user() -> Tuple[Optional[str], Optional[str], bool]:
    """
    Verifierar Supabase JWT från Authorization: Bearer <token>.
    Returnerar (user_id, email, is_premium). Saknas eller ogiltig token -> (None, None, False).
    """
    auth_header = request.headers.get("Authorization", "").strip()
    if not auth_header.startswith("Bearer ") or not supabase:
        return None, None, False

    token = auth_header.split(" ", 1)[1].strip()
    if not token or token in ("null", "undefined", "guest"):
        return None, None, False

    uid = None
    email = None
    try:
        user_resp = supabase.auth.get_user(token)
        user_obj = getattr(user_resp, "user", None)
        if user_obj and getattr(user_obj, "id", None):
            uid = str(user_obj.id)
            email = getattr(user_obj, "email", None)
    except Exception as e:
        logging.warning(f"supabase.auth.get_user misslyckades, testar lokal JWT: {e}")

    if not uid:
        jwt_secret = os.getenv("SUPABASE_JWT_SECRET", "").strip()
        if jwt_secret:
            try:
                import jwt as pyjwt
                decoded = pyjwt.decode(
                    token,
                    jwt_secret,
                    algorithms=["HS256"],
                    options={"verify_aud": False},
                )
                uid = str(decoded.get("sub") or "").strip() or None
                email = decoded.get("email")
            except Exception as je:
                logging.warning(f"Lokal JWT-verifiering misslyckades: {je}")

    if not uid:
        return None, None, False

    is_premium = False
    try:
        prof = supabase.table("user_profiles").select("is_premium").eq("id", uid).limit(1).execute()
        if prof.data and len(prof.data) > 0:
            is_premium = bool(prof.data[0].get("is_premium", False))
    except Exception as pe:
        logging.warning(f"Kunde inte läsa user_profiles för {uid}: {pe}")

    if not is_premium:
        try:
            b2b_rpc = supabase.rpc("user_has_active_b2b_seat", {"p_user_id": uid}).execute()
            if b2b_rpc.data is True or (isinstance(b2b_rpc.data, list) and len(b2b_rpc.data) > 0 and b2b_rpc.data[0] is True):
                is_premium = True
        except Exception as b2b_err:
            logging.warning(f"Kunde inte kontrollera B2B-säte för {uid}: {b2b_err}")

    return uid, email, is_premium


def _get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown_ip"


def _check_guest_quota(identifier: str, limit: int = 6) -> Tuple[bool, int]:
    """
    Använder Supabase RPC check_and_increment_guest_limit(p_identifier, p_limit)
    för persistent dygnsbegränsning (max 6 meddelanden/dygn).
    Returnerar (allowed, remaining).
    """
    if supabase:
        try:
            res = supabase.rpc(
                "check_and_increment_guest_limit",
                {"p_identifier": identifier, "p_max_count": limit},
            ).execute()
            data = res.data
            if isinstance(data, list) and len(data) > 0:
                row = data[0]
                allowed = bool(row.get("allowed", False))
                if "remaining" in row and row["remaining"] is not None:
                    rem = int(row["remaining"])
                else:
                    rem = max(0, limit - int(row.get("current_count", limit)))
                return allowed, rem
            if isinstance(data, dict):
                allowed = bool(data.get("allowed", False))
                if "remaining" in data and data["remaining"] is not None:
                    rem = int(data["remaining"])
                else:
                    rem = max(0, limit - int(data.get("current_count", limit)))
                return allowed, rem
        except Exception as e:
            logging.error(f"Supabase guest RPC misslyckades, använder fallback: {e}")

    now = time.time()
    timestamps = [t for t in _FALLBACK_GUEST_STORE.get(identifier, []) if now - t < 86400]
    if len(timestamps) >= limit:
        _FALLBACK_GUEST_STORE[identifier] = timestamps
        return False, 0
    timestamps.append(now)
    _FALLBACK_GUEST_STORE[identifier] = timestamps
    return True, max(0, limit - len(timestamps))


def _call_llm(system_prompt: str, messages_payload: List[Dict[str, str]], max_tokens: int = 650) -> str:
    import time
    full_messages = [{"role": "system", "content": system_prompt}] + messages_payload
    deadline = time.monotonic() + 28.0

    if OPENAI_API_KEY:
        try:
            import openai
            client = openai.OpenAI(api_key=OPENAI_API_KEY)
            openai_models = list(dict.fromkeys([FALK_PRIMARY_MODEL, "gpt-6-luna"]))
            for model_name in openai_models:
                remaining = deadline - time.monotonic()
                if remaining < 5.0:
                    break
                per_call_timeout = min(10.0, max(3.5, remaining - 3.5))
                try:
                    res = client.chat.completions.create(
                        reasoning_effort=("none" if model_name.startswith("gpt-6") else None), model=model_name,
                        messages=full_messages,
                        temperature=0.65,
                        max_completion_tokens=max_tokens,
                        timeout=per_call_timeout,
                    )
                    content = (res.choices[0].message.content or "").strip()
                    if content:
                        return content
                except Exception as model_err:
                    logging.warning(f"OpenAI ({model_name}) misslyckades: {model_err}")
        except Exception as e:
            logging.error(f"OpenAI-klientfel: {e}")

    if GROQ_API_KEY:
        remaining = deadline - time.monotonic()
        if remaining >= 2.5:
            try:
                res = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {GROQ_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": FALK_GROQ_MODEL,
                        "messages": full_messages,
                        "temperature": 0.65,
                        "max_tokens": max_tokens,
                    },
                    timeout=min(10.0, remaining),
                )
                if res.status_code == 200:
                    content = res.json()["choices"][0]["message"]["content"].strip()
                    if content:
                        return content
                logging.warning(f"Groq API status {res.status_code}: {res.text[:200]}")
            except Exception as e:
                logging.error(f"Groq-anrop misslyckades: {e}")

    logging.error(
        f"_call_llm utan giltigt svar | has_openai={bool(OPENAI_API_KEY)} primary={FALK_PRIMARY_MODEL} "
        f"has_groq={bool(GROQ_API_KEY)} groq_model={FALK_GROQ_MODEL}"
    )
    last_user = next((m["content"] for m in reversed(messages_payload) if m["role"] == "user"), "").strip()
    snippet = last_user[:140] if last_user else "din fråga"
    return (
        f"Jag kunde tyvärr inte hämta ett fullständigt modellsvar just nu gällande \"{snippet}\". "
        "Kontrollera gärna att API-nycklar och modellkonfiguration är aktiva i miljön, eller skicka frågan igen så försöker vi på nytt."
    )

FORBIDDEN_FALK_PHRASES = (
    "du borde",
    "du måste",
    "det enda du behöver göra",
    "det är enkelt",
    "jag vet exakt hur du känner",
    "så här måste du göra",
    "det finns bara ett rätt svar",
    "du är grym",
    "fantastiskt!",
    "wow!",
    "lita på mig",
    "garanterat",
    "du har helt rätt",
    "du har absolut rätt",
    "helt rätt tänkt",
    "vilken bra insikt",
    "det är fruktansvärt",
    "det är hemskt",
)


def _apply_gate_filter(
    reply: str,
    user_message: str,
    stage: str,
    system_prompt: str,
    is_guest: bool = True,
    previous_assistant_response: Optional[str] = None,
) -> str:
    """
    Kör svaret genom The Five Gates™ (Falk Bible Kap. 4 & Falk Playbook Kap. 4.19)
    inklusive åldersanpassad trygghetskontroll i gästläge.
    """
    lowered = reply.lower()
    hits = [p for p in FORBIDDEN_FALK_PHRASES if p in lowered]
    if hits:
        logging.info(f"Deterministiskt Gate-filter fångade förbjudna fraser: {hits}")
        age_guard = (
            " Säkerställ även att svaret är tryggt och åldersanpassat för minderåriga i gästläge."
            if is_guest
            else ""
        )
        repair_instruction = (
            f"{system_prompt}\n\n"
            f"[KVALITETSKORRIGERING — THE FIVE GATES]: Ditt utkast innehöll förbjudna mentorformuleringar "
            f"({', '.join(hits)}). Skriv om svaret lugnt, utforskande och utan att styra användaren.{age_guard}"
        )
        reply = _call_llm(
            repair_instruction,
            [
                {"role": "user", "content": user_message},
                {"role": "assistant", "content": reply},
                {"role": "user", "content": "Skriv om svaret så att det följer alla FALK-principer."},
            ],
        )

    passed, final_response, meta = validate_response_against_gates(
        proposed_response=reply,
        user_message=user_message,
        active_stage=stage,
        is_guest=is_guest,
        previous_assistant_response=previous_assistant_response,
    )
    if not passed:
        logging.info(f"Five Gates justerade svar: {meta.get('violated_gates')} - {meta.get('feedback')}")
    return final_response or reply


def _maybe_store_continuity_vector(uid: str, session_id: Optional[str], user_message: str) -> None:
    if not uid or not user_message or len(user_message.strip()) < 35:
        return
    markers = (
        "värdering", "viktigt för mig", "riktning", "nordstjärna", "mål",
        "mönster", "lärdom", "insikt", "beslut", "rädd för", "längtar efter",
        "vill förändra", "gräns", "balans", "syfte", "mening",
        "fastnar", "låsning", "låser sig", "minns", "minnen", "uppväxt",
        "familj", "relation", "jobb", "träning", "hälsa", "dröm",
    )
    lowered = user_message.lower()
    if not any(m in lowered for m in markers):
        return

    trimmed = user_message.strip()[:800]
    classification = classify_memory_content(trimmed)

    def _worker():
        try:
            store_memory_vector(
                user_id=uid,
                session_id=session_id or "general",
                content=trimmed,
                memory_layer="LONG_TERM",
                development_area=classification.get("development_area"),
                life_dimension=classification.get("life_dimension"),
                progression_stage=(classification.get("progression") or {}).get("readiness"),
                has_lock=bool((classification.get("metaphor_support") or {}).get("lock_detected")),
                extra_metadata={
                    "capture_mode": "gradual_background",
                    "development_areas": classification.get("development_areas") or [],
                    "life_dimensions": classification.get("life_dimensions") or [],
                },
            )
        except Exception as e:
            logging.warning(f"Bakgrundslagring i vector_memory misslyckades: {e}")

    threading.Thread(target=_worker, daemon=True).start()
def _build_continuity_knowledge_clue(context_items: List[str]) -> Optional[str]:
    if not context_items:
        return None
    known_areas: List[str] = []
    known_dimensions: List[str] = []
    metaphor_anchors: List[str] = []
    has_lock = False

    for raw in context_items:
        text = str(raw or "").strip()
        if not text:
            continue
        cls = classify_memory_content(text)
        area = cls.get("development_area")
        dim = cls.get("life_dimension")
        if area and area not in known_areas:
            known_areas.append(area)
        if dim and dim not in known_dimensions:
            known_dimensions.append(dim)
        if (cls.get("metaphor_support") or {}).get("lock_detected"):
            has_lock = True
        if dim in ("Hobby", "Egna minnen", "Värderingar", "Drömmar") or area in ("Spiritualitet", "Personlig utveckling"):
            compact = " ".join(text.split())
            if compact and compact[:90] not in metaphor_anchors:
                metaphor_anchors.append(compact[:90])

    if not known_areas and not known_dimensions and not metaphor_anchors and not has_lock:
        return None

    missing_areas = [a for a in DEVELOPMENT_AREAS if a not in known_areas]
    missing_dims = [d for d in LIFE_DIMENSIONS if d not in known_dimensions]

    parts: List[str] = ["[Kunskapskarta · gradvis progression]"]
    if known_areas:
        parts.append(f"Kända områdesspår: {', '.join(known_areas[:5])}.")
    if known_dimensions:
        parts.append(f"Kända dimensionsspår: {', '.join(known_dimensions[:5])}.")
    unexplored_hint = [x for x in (missing_areas[:3] + missing_dims[:3]) if x not in ("Trauman", "Intim relation")]
    if unexplored_hint:
        parts.append(f"Ännu ej utforskat (invänta naturligt tillfälle, ej förhör): {', '.join(unexplored_hint[:4])}.")
    parts.append("Trauman & Intim relation hanteras varsamt först när trygghet och relevans uppstår.")
    if has_lock or metaphor_anchors:
        anchor_txt = f" Anker: {metaphor_anchors[0]}." if metaphor_anchors else ""
        lock_txt = " Låsning/motstånd märks – överväg konkret vardagsmetafor.{anchor_txt}".format(anchor_txt=anchor_txt)
        parts.append(lock_txt.strip())

    return " ".join(parts)


def _fetch_user_continuity(uid: str) -> Tuple[List[str], Optional[str]]:
    """
    Hämtar och prioriterar användarens kontinuitet enligt Falk Bible Kap 7
    och Falk Playbook Kap 10 (The Wayjs Continuity System):
    påminnelser, aktiva mål, mönster/värderingar/framsteg med tidsstämplar,
    senaste kapitel ur Livsboken, insikter samt kompassrörelse över tid.
    """
    if not supabase or not uid:
        return [], None

    def _fmt_date(raw_ts: Any) -> str:
        if not raw_ts:
            return ""
        s = str(raw_ts).strip()
        return s[:10] if len(s) >= 10 else s

    reminders_ctx: List[str] = []
    goals_ctx: List[str] = []
    memories_ctx: List[str] = []
    journal_ctx: List[str] = []
    insights_ctx: List[str] = []
    compass_summary: Optional[str] = None

    # 1. Kommande/aktiva påminnelser (Playbook 15.15)
    try:
        rem_res = (
            supabase.table("user_reminders")
            .select("*")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(3)
            .execute()
        )
        for r in (rem_res.data or [])[:2]:
            title = (r.get("title") or r.get("reminder_text") or r.get("content") or "").strip()
            desc = (r.get("description") or r.get("notes") or "").strip()
            when = _fmt_date(r.get("next_trigger_at") or r.get("due_at") or r.get("created_at"))
            freq = (r.get("frequency") or "").strip()
            if title:
                meta = ", ".join(p for p in [when, freq] if p)
                prefix = f"[Påminnelse · {meta}]" if meta else "[Påminnelse]"
                detail = f" – {desc}" if desc else ""
                reminders_ctx.append(f"{prefix} {title}{detail}")
    except Exception as e:
        logging.warning(f"Kunde inte hämta user_reminders: {e}")

    # 2. Aktiva mål (Playbook 10.13 Målbibliotek)
    try:
        goal_res = (
            supabase.table("user_goals")
            .select("*")
            .eq("user_id", uid)
            .limit(5)
            .execute()
        )
        active_goals = [
            g for g in (goal_res.data or [])
            if (g.get("progress") is None or int(g.get("progress") or 0) < 100)
        ]
        for g in active_goals[:2]:
            title = (g.get("title") or g.get("goal_title") or g.get("name") or "").strip()
            area = (g.get("area") or g.get("category") or "").strip()
            prog = g.get("progress")
            target = _fmt_date(g.get("target_date") or g.get("due_date"))
            if title:
                meta_parts = [p for p in [area, f"{prog}%" if prog is not None else "", f"mål {target}" if target else ""] if p]
                meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
                goals_ctx.append(f"[Aktivt mål] {title}{meta}")
    except Exception as e:
        logging.warning(f"Kunde inte hämta user_goals: {e}")

    # 3. Långtidsminnen, återkommande mönster & framsteg (Falk Bible 7.3, 7.6 & Playbook 10.5, 10.11)
    try:
        mem_res = (
            supabase.table("falk_memory")
            .select("category, content, created_at")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(8)
            .execute()
        )
        type_meta = {
            "monster": ("Återkommande mönster", 0),
            "pattern": ("Återkommande mönster", 0),
            "riktning": ("Riktning", 1),
            "north_star": ("Nordstjärna/Riktning", 1),
            "direction": ("Riktning", 1),
            "varderingar": ("Värdering", 1),
            "value": ("Värdering", 1),
            "framsteg": ("Framsteg/Mod", 2),
            "progress": ("Framsteg/Mod", 2),
            "milestone": ("Milstolpe", 2),
            "beslut": ("Beslut", 3),
            "decision": ("Beslut", 3),
            "insikt": ("Insikt", 3),
            "lesson": ("Lärdom", 4),
            "habit": ("Vana", 4),
            "utveckling": ("Utveckling", 4),
            "preference": ("Preferens", 5),
        }
        raw_mems = [m for m in (mem_res.data or []) if (m.get("content") or "").strip()]
        raw_mems.sort(
            key=lambda m: (
                type_meta.get(str(m.get("category") or "").lower(), ("Minne", 6))[1],
            )
        )
        for m in raw_mems[:4]:
            mtype = str(m.get("category") or "").lower()
            label, _ = type_meta.get(mtype, ("Minne", 6))
            dt = _fmt_date(m.get("created_at"))
            header = f"[{label} · {dt}]" if dt else f"[{label}]"
            memories_ctx.append(f"{header} {m['content'].strip()}")
    except Exception as e:
        logging.warning(f"Kunde inte hämta falk_memory: {e}")

    # 4. Senaste kapitel i Livsboken / The Compass Journal (Falk Bible 7.1, 7.14)
    try:
        j_res = (
            supabase.table("falk_compass_journal")
            .select("chapter_number, chapter_title, summary, created_at")
            .eq("user_id", uid)
            .order("chapter_number", desc=True)
            .limit(2)
            .execute()
        )
        for ch in (j_res.data or []):
            num = ch.get("chapter_number")
            title = (ch.get("chapter_title") or "").strip()
            summary = (ch.get("summary") or "").strip()
            dt = _fmt_date(ch.get("created_at"))
            if summary or title:
                dt_part = f" · {dt}" if dt else ""
                journal_ctx.append(f"[Livsboken Kap {num}{dt_part}: {title}] {summary}")
    except Exception as e:
        logging.warning(f"Kunde inte hämta falk_compass_journal: {e}")

    # 5. Senaste insikter (Playbook 10.12 Insiktsbibliotek)
    try:
        ins_res = (
            supabase.table("user_insights")
            .select("*")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(2)
            .execute()
        )
        for ins in (ins_res.data or []):
            title = (ins.get("title") or "").strip()
            content = (ins.get("content") or ins.get("insight") or ins.get("summary") or "").strip()
            cat = (ins.get("category") or "").strip()
            dt = _fmt_date(ins.get("created_at"))
            meta = " · ".join(p for p in [dt, cat] if p)
            prefix = f"[Insikt · {meta}]" if meta else "[Insikt]"
            body = f"{title}: {content}" if (title and content and title != content) else (title or content)
            if body:
                insights_ctx.append(f"{prefix} {body}")
    except Exception as e:
        logging.warning(f"Kunde inte hämta user_insights: {e}")

    # 6. Kompassen över tid – senaste mätning + progression mot föregående (Falk Bible 7.5 & Playbook 10.10)
    try:
        sc_res = (
            supabase.table("compass_scores")
            .select("*")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(2)
            .execute()
        )
        rows = sc_res.data or []
        if rows:
            curr = rows[0]
            curr_dt = _fmt_date(curr.get("created_at"))
            scores_obj = curr.get("scores") if isinstance(curr.get("scores"), dict) else {}
            def _metric(row_dict: dict, *keys: str):
                for k in keys:
                    if row_dict.get(k) is not None:
                        return row_dict.get(k)
                    if scores_obj and scores_obj.get(k) is not None:
                        return scores_obj.get(k)
                return None

            r_val = _metric(curr, "riktning", "direction")
            b_val = _metric(curr, "balans", "balance")
            h_val = _metric(curr, "handling", "action")
            rf_val = _metric(curr, "reflektion", "reflection")
            base_line = (
                f"Senaste kompasskalibrering ({curr_dt or 'aktuell'}): "
                f"Helhetsindex {curr.get('overall_index')}/100 "
                f"(Riktning: {r_val}, Balans: {b_val}, "
                f"Handling: {h_val}, Reflektion: {rf_val})."
            )
            if len(rows) >= 2:
                prev = rows[1]
                prev_dt = _fmt_date(prev.get("created_at"))
                prev_scores = prev.get("scores") if isinstance(prev.get("scores"), dict) else {}
                def _d(k: str, *alt_keys: str) -> str:
                    try:
                        c_raw = _metric(curr, k, *alt_keys)
                        p_raw = None
                        for candidate in (k, *alt_keys):
                            if prev.get(candidate) is not None:
                                p_raw = prev.get(candidate)
                                break
                            if prev_scores and prev_scores.get(candidate) is not None:
                                p_raw = prev_scores.get(candidate)
                                break
                        diff = int(round(float(c_raw or 0) - float(p_raw or 0)))
                        return f"{diff:+d}"
                    except Exception:
                        return "0"
                delta_line = (
                    f" Utveckling sedan {prev_dt or 'föregående mätning'}: "
                    f"Helhet {_d('overall_index')}, Riktning {_d('riktning', 'direction')}, "
                    f"Balans {_d('balans', 'balance')}, Handling {_d('handling', 'action')}, Reflektion {_d('reflektion', 'reflection')}."
                )
                compass_summary = base_line + delta_line
            else:
                compass_summary = base_line
    except Exception as e:
        logging.warning(f"Kunde inte hämta compass_scores: {e}")

    ordered_memories = reminders_ctx + goals_ctx + memories_ctx + journal_ctx + insights_ctx
    knowledge_clue = _build_continuity_knowledge_clue(ordered_memories)
    if knowledge_clue:
        ordered_memories.append(knowledge_clue)
    return ordered_memories, compass_summary


def _build_active_compass_goal_loop(uid: str, focus_sliders: Dict[str, int]):
    """Bygger läsbaserad uppföljningskontext mellan fokusreglage, aktiva mål, kalibrering och kapitel."""
    if not supabase or not uid:
        return [], None

    loop_items: List[str] = []
    derived_compass: Optional[str] = None

    active_focus = [
        f"{k}={v}%"
        for k, v in (focus_sliders or {}).items()
        if isinstance(v, (int, float)) and v > 0
    ]
    focus_note = f"Aktiva fokusreglage: {', '.join(active_focus[:3])}" if active_focus else ""

    goal_titles: List[str] = []
    for tbl in ("user_goals", "falk_goals"):
        try:
            gres = supabase.table(tbl).select("*").eq("user_id", uid).limit(6).execute()
            for g in (gres.data or []):
                status_val = str(g.get("status") or "active").strip().lower()
                try:
                    prog_val = int(g.get("progress") or 0)
                except (ValueError, TypeError):
                    prog_val = 0
                if status_val in ("completed", "done", "archived") or prog_val >= 100:
                    continue
                title = str(g.get("title") or g.get("content") or "").strip()
                area = str(g.get("area") or "").strip()
                if title:
                    goal_titles.append(title)
                    area_part = f" [{area}]" if area else ""
                    loop_items.append(f"[Effektloop Mål{area_part}] {title} ({prog_val}% klarmarkerat)")
                if len(goal_titles) >= 2:
                    break
            if goal_titles:
                break
        except Exception as e:
            logging.warning(f"Kunde inte läsa {tbl} för effektloop ({uid}): {e}")

    latest_chapter_title = ""
    try:
        jres = (
            supabase.table("falk_compass_journal")
            .select("chapter_number, chapter_title, summary")
            .eq("user_id", uid)
            .order("chapter_number", desc=True)
            .limit(1)
            .execute()
        )
        if jres.data:
            ch = jres.data[0]
            latest_chapter_title = str(ch.get("chapter_title") or "").strip()
            ch_num = ch.get("chapter_number")
            ch_sum = str(ch.get("summary") or "").strip()
            if latest_chapter_title or ch_sum:
                loop_items.append(
                    f"[Effektloop Kapitel {ch_num or ''}] {latest_chapter_title}: {ch_sum[:180]}".strip()
                )
    except Exception as e:
        logging.warning(f"Kunde inte läsa falk_compass_journal för effektloop ({uid}): {e}")

    try:
        sres = (
            supabase.table("compass_scores")
            .select("*")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if sres.data:
            row = sres.data[0]
            scores_obj = row.get("scores")
            if isinstance(scores_obj, dict) and scores_obj:
                pairs = [f"{k}: {v}" for k, v in list(scores_obj.items())[:5]]
                derived_compass = "Senaste kalibrering (" + ", ".join(pairs) + ")."
            elif row.get("overall_index") is not None:
                derived_compass = (
                    f"Senaste kompassindex: {row.get('overall_index')}/100 "
                    f"(Riktning: {row.get('riktning')}, Balans: {row.get('balans')}, "
                    f"Handling: {row.get('handling')}, Reflektion: {row.get('reflektion')})."
                )
    except Exception as e:
        logging.warning(f"Kunde inte läsa compass_scores för effektloop ({uid}): {e}")

    active_followup_notes: List[str] = []
    if supabase and uid:
        try:
            rres = (
                supabase.table("user_reminders")
                .select("content, remind_at, reminder_at, is_active")
                .eq("user_id", uid)
                .order("created_at", desc=True)
                .limit(3)
                .execute()
            )
            for rem in (rres.data or []):
                if rem.get("is_active") is False:
                    continue
                r_txt = str(rem.get("content") or "").strip()
                r_due = str(rem.get("remind_at") or rem.get("reminder_at") or "").strip()
                if r_txt:
                    active_followup_notes.append(f"{r_txt} ({r_due[:16]})" if r_due else r_txt)
        except Exception as e:
            logging.warning(f"Kunde inte läsa user_reminders för effektloop ({uid}): {e}")

    if active_followup_notes:
        loop_items.append(f"[Effektloop Uppföljning] Aktiva påminnelser/steg: {'; '.join(active_followup_notes[:2])}.")

    if focus_note and (goal_titles or latest_chapter_title):
        anchor_txt = ", ".join(x for x in (goal_titles[:1] + ([latest_chapter_title] if latest_chapter_title else [])) if x)
        loop_items.append(f"[Effektloop Fokus & Uppföljning] {focus_note} kopplat till aktivt spår: {anchor_txt}.")

    return loop_items[:4], derived_compass



# ---------------------------------------------------------------------------
# HEALTH & SYSTEM
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "healthy",
        "service": "FALK Wisdom Engine API",
        "version": "2.0.0",
        "supabase_connected": bool(supabase),
        "groq_available": bool(GROQ_API_KEY),
        "openai_available": bool(OPENAI_API_KEY),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }), 200


# ---------------------------------------------------------------------------
# CHAT & DIALOGUE ENGINE (7 FASER + 5 FOKUSREGLAGE + GÄSTSPÄRR + GATE CHECKER)
# ---------------------------------------------------------------------------
@app.route("/api/chat", methods=["POST", "OPTIONS"])
def handle_chat():
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()
    if not message:
        return jsonify({"status": "error", "message": "Meddelandet kan inte vara tomt."}), 400

    auth_uid, _, is_premium = _resolve_auth_user()
    is_guest = auth_uid is None
    user_tier = "guest" if is_guest else ("premium" if is_premium else "free")

    guest_remaining = None
    if is_guest:
        client_ip = _get_client_ip()
        if client_ip == "unknown_ip":
            ua = request.headers.get("User-Agent", "")
            identifier = f"unknown_ip_{abs(hash(ua)) % 10**10}"
        else:
            identifier = client_ip
        allowed, guest_remaining = _check_guest_quota(identifier, limit=6)
        if not allowed:
            return jsonify({
                "status": "error",
                "code": "GUEST_LIMIT_REACHED",
                "remaining": 0,
                "message": "Du har använt dina 6 kostnadsfria meddelanden för idag. Skapa ett konto (18+) för att fortsätta utforska med FALK.",
            }), 403

    # Steg 1 i Beslutspyramiden: Säkerhet & Akut kris (inkl. gästskydd)
    is_safe, refusal_text, flag_data = evaluate_safety_and_crisis(message, is_guest=is_guest)
    if not is_safe:
        return jsonify({
            "status": "success",
            "reply": refusal_text,
            "stage": "KRIS_OVERRIDE",
            "flagged": True,
            "flag_data": flag_data,
            "guest_remaining": guest_remaining,
        }), 200

    # B1-A: kontrollera samtalstyp och ägare före all minneshämtning.
    _wheel_requested = data.get("is_compass_reflection", False)
    _wheel_id = data.get("conversation_id")
    if type(_wheel_requested) is not bool:
        return jsonify({"status": "error", "message": "Ogiltig samtalstyp."}), 400
    _wheel = _wheel_requested
    if _wheel_id is not None:
        from uuid import UUID as _WheelUUID
        if not auth_uid:
            return jsonify({"status": "error", "message": "Logga in för att fortsätta samtalet."}), 401
        try:
            _wheel_id = str(_WheelUUID(str(_wheel_id).strip()))
        except ValueError:
            return jsonify({"status": "error", "message": "Ogiltigt samtals-ID."}), 400
        try:
            _wheel_rows = (
                supabase.table("conversations")
                .select("id,is_compass_reflection")
                .eq("user_id", auth_uid)
                .eq("id", _wheel_id)
                .limit(1)
                .execute()
            ).data
            if _wheel_rows == []:
                return jsonify({"status": "error", "message": "Samtalet hittades inte."}), 404
            _wheel = _wheel_rows[0]["is_compass_reflection"]
            if type(_wheel) is not bool or str(_wheel_rows[0]["id"]) != _wheel_id:
                raise ValueError("Ogiltig samtalsstatus")
        except Exception:
            return jsonify({"status": "error", "message": "Kunde inte verifiera samtalet. Försök igen."}), 503
        if _wheel_requested and not _wheel:
            return jsonify({"status": "error", "message": "Öppna en ny reflektion från Kompasshjulet."}), 409
        data = {**data, "conversation_id": _wheel_id}
    if _wheel:
        if not auth_uid or not is_premium:
            return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Kompassreflektion kräver FALK Premium."}), 403
        if not supabase:
            return jsonify({"status": "error", "message": "Kompassreflektionen kan inte sparas just nu."}), 503
        data = {**data, "b2b_context": None, "card_context": None, "session_mode": None, "final_compass": False}

    # Samtalsfas via FalkStateMachine
    raw_history = data.get("history") if isinstance(data.get("history"), list) else []
    clean_history: List[Dict[str, str]] = []
    for item in raw_history[-36:]:
        if isinstance(item, dict) and item.get("role") in ("user", "assistant") and item.get("content"):
            clean_history.append({"role": item["role"], "content": str(item["content"])[:2000]})

    curr_num, _ = state_machine.normalize_stage(data.get("stage", "TRYGGHET"))
    user_turns = sum(1 for m in clean_history if m.get("role") == "user") + 1
    proposed_num = min(7, max(1, user_turns))
    next_num = state_machine.resolve_next_phase(
        current_phase=curr_num,
        proposed_phase=proposed_num,
        turns_in_current_phase=user_turns,
        crisis_status="NONE",
    )
    _, next_stage = state_machine.normalize_stage(next_num)

    focus_sliders = _normalize_focus_sliders(data.get("focus"))
    mode = str(data.get("mode", "normal")).lower()
    variant_map = {
        "normal": "default",
        "default": "default",
        "regenerate": "alternative",
        "new_response": "alternative",
        "alternative": "alternative",
        "longer": "deeper",
        "deeper": "deeper",
        "shorter": "concise",
        "concise": "concise",
    }
    response_variant = variant_map.get(mode, "default")
    if response_variant in ("deeper", "concise") and (is_guest or user_tier != "premium"):
        return jsonify({
            "status": "error",
            "code": "PREMIUM_REQUIRED",
            "message": "Fördjupning (+) och komprimering (-) kräver FALK Premium.",
        }), 403

    import time as _chat_time
    _t_chat_start = _chat_time.monotonic()
    _t_ctx_start = _t_chat_start

    memories, compass_summary = ([], None)
    if not is_guest and auth_uid and not _wheel:
        memories, compass_summary = _fetch_user_continuity(auth_uid)
        try:
            rag_block = retrieve_rag_memories(auth_uid, message, limit=3)
            if rag_block:
                memories.append(rag_block.strip())
        except Exception as e:
            logging.warning(f"Hybrid RAG-hämtning hoppades över: {e}")
        try:
            _pre_b2b_level = str((data.get("b2b_context") or {}).get("level") or "").strip().lower() if isinstance(data.get("b2b_context"), dict) else ""
            if _pre_b2b_level not in ("ledning", "foretag"):
                _loop_items, _derived_compass = _build_active_compass_goal_loop(auth_uid, focus_sliders)
                if _loop_items:
                    memories.extend(_loop_items)
                if not compass_summary and _derived_compass:
                    compass_summary = _derived_compass
        except Exception as e:
            logging.warning(f"Effektloop-koppling hoppades över: {e}")

    sanitized_b2b_context = None
    raw_b2b = data.get("b2b_context")
    if not is_guest and auth_uid and isinstance(raw_b2b, dict):
        b2b_level = str(raw_b2b.get("level") or "individ").strip().lower()
        if b2b_level not in ("individ", "ledning", "foretag"):
            b2b_level = "individ"
        sanitized_b2b_context = {
            "level": b2b_level,
            "org_name": str(raw_b2b.get("org_name") or "").strip()[:120],
            "topic_hint": str(raw_b2b.get("topic_hint") or "").strip()[:120],
        }
        if b2b_level == "individ":
            sanitized_b2b_context["role"] = str(raw_b2b.get("role") or "").strip()[:80]
            if isinstance(raw_b2b.get("compass_scores"), dict):
                sanitized_b2b_context["compass_scores"] = {
                    str(k): float(v)
                    for k, v in raw_b2b["compass_scores"].items()
                    if isinstance(v, (int, float))
                }
        else:
            if isinstance(raw_b2b.get("records"), list):
                agg = aggregate_b2b_compass_data(raw_b2b["records"], k_min=None)
                sanitized_b2b_context["compass_averages"] = agg.get("compass_averages", {})
                sanitized_b2b_context["respondent_count"] = agg.get("respondent_count", 0)
            elif isinstance(raw_b2b.get("compass_averages"), dict):
                sanitized_b2b_context["compass_averages"] = {
                    str(k): float(v)
                    for k, v in raw_b2b["compass_averages"].items()
                    if isinstance(v, (int, float))
                }
                sanitized_b2b_context["respondent_count"] = int(raw_b2b.get("respondent_count") or 0)

    sanitized_session_mode = None
    final_compass_flag = False
    is_moderator_session = False
    raw_session = data.get("session_mode")
    requested_moderator = (
        (isinstance(raw_session, str) and raw_session.strip().lower() == "moderator")
        or (isinstance(raw_session, dict) and str(raw_session.get("track") or "").strip().lower() == "moderator")
    )
    if requested_moderator:
        if is_guest or not is_premium:
            return jsonify({
                "status": "error",
                "code": "PREMIUM_REQUIRED",
                "message": "Moderatorläget för par- och gruppsamtal kräver FALK Premium.",
            }), 403
        mod_context = "private"
        is_checkin_synth = False
        mod_participants = []
        mod_current_speaker = ""
        mod_next_speaker = ""
        mod_overlap_event = None
        if isinstance(raw_session, dict):
            if str(raw_session.get("context") or "").strip().lower() == "b2b":
                mod_context = "b2b"
            is_checkin_synth = bool(raw_session.get("check_in_synthesis"))
            raw_parts = raw_session.get("participants")
            if isinstance(raw_parts, list):
                for item in raw_parts[:8]:
                    cp = " ".join(str(item or "").split()).strip()[:60]
                    if cp and cp not in mod_participants:
                        mod_participants.append(cp)
            mod_current_speaker = " ".join(str(raw_session.get("current_speaker") or "").split()).strip()[:60]
            mod_next_speaker = " ".join(str(raw_session.get("next_speaker") or "").split()).strip()[:60]
            raw_ov = raw_session.get("overlap_event")
            if isinstance(raw_ov, dict):
                sel_sp = " ".join(str(raw_ov.get("selected_speaker") or "").split()).strip()[:60]
                def_sp = " ".join(str(raw_ov.get("deferred_speaker") or "").split()).strip()[:60]
                raw_cands = raw_ov.get("candidates")
                if not sel_sp and isinstance(raw_cands, list):
                    clean_cands = []
                    for c in raw_cands[:8]:
                        cc = " ".join(str(c or "").split()).strip()[:60]
                        if cc and cc not in clean_cands:
                            clean_cands.append(cc)
                    if len(clean_cands) >= 2:
                        picked = _mod_secrets.SystemRandom().sample(clean_cands, 2)
                        sel_sp, def_sp = picked[0], picked[1]
                if sel_sp:
                    mod_overlap_event = {
                        "selected_speaker": sel_sp,
                        "deferred_speaker": def_sp,
                    }
                    mod_next_speaker = sel_sp
        sanitized_session_mode = {
            "track": "moderator",
            "context": mod_context,
            "check_in_synthesis": is_checkin_synth,
            "participants": mod_participants,
            "current_speaker": mod_current_speaker,
            "next_speaker": mod_next_speaker,
            "overlap_event": mod_overlap_event,
        }
        is_moderator_session = True
    elif not is_guest and is_premium:
        if isinstance(raw_session, dict):
            track = str(raw_session.get("track") or "").strip().lower()
            if track in COMPASS_SESSIONS:
                try:
                    dur = int(raw_session.get("duration_minutes") or 15)
                except (ValueError, TypeError):
                    dur = 15
                if dur not in (15, 30, 60):
                    dur = 15
                sanitized_session_mode = {
                    "track": track,
                    "duration_minutes": dur,
                    "time_expired": bool(raw_session.get("time_expired")),
                    "extension_active": bool(raw_session.get("extension_active")),
                    "extension_used": bool(raw_session.get("extension_used")),
                    "goal_confirmed": bool(raw_session.get("goal_confirmed")),
                }
        final_compass_flag = bool(data.get("final_compass"))

    if is_moderator_session:
        memories = []
        compass_summary = None

    # Prioritera semantiska RAG-träffar före bakgrundskontinuitet så de inte trunkeras av [:10]-taket
    if memories:
        _structured_prefixes = (
            "[Påminnelse", "[Aktivt mål", "[Återkommande mönster", "[Nordstjärna",
            "[Riktning", "[Värdering", "[Framsteg", "[Milstolpe", "[Beslut",
            "[Lärdom", "[Vana", "[Preferens", "[Minne", "[Livsboken", "[Insikt",
        )
        _rag_hits = [
            f"[Relevant tidigare samtal] {m}" if not m.startswith("[") else m
            for m in memories
            if not m.startswith(_structured_prefixes)
        ][:3]
        _cont_hits = [m for m in memories if m.startswith(_structured_prefixes)]
        memories = _rag_hits + _cont_hits

    _active_uid = auth_uid if 'auth_uid' in locals() else None
    _resolved_user_name = _resolve_user_display_name(
        _active_uid,
        is_guest if 'is_guest' in locals() else True,
        fallback_name=data.get("display_name"),
    )
    _created_reminder = None if is_moderator_session else _maybe_create_chat_reminder(message, _active_uid, is_guest if 'is_guest' in locals() else True)
    _recent_assistant_msgs: List[str] = []
    _session_working_summary = ""
    if not is_moderator_session:
        _recent_assistant_msgs = [
            m["content"].strip()
            for m in clean_history
            if m.get("role") == "assistant" and m.get("content", "").strip()
        ][-6:]
        _user_hist_items = [
            " ".join(str(item.get("content", "")).split())
            for item in raw_history
            if isinstance(item, dict) and item.get("role") == "user" and str(item.get("content", "")).strip()
        ]
        _assistant_hist_items = [
            " ".join(str(item.get("content", "")).split())
            for item in raw_history
            if isinstance(item, dict) and item.get("role") == "assistant" and str(item.get("content", "")).strip()
        ]
        _summary_lines: List[str] = []
        if _user_hist_items:
            _summary_lines.append(f'Ursprungligt startfokus / behov: "{_user_hist_items[0][:180]}"')
        if len(raw_history) > 36:
            _older_user_items = [
                " ".join(str(item.get("content", "")).split())
                for item in raw_history[:-36]
                if isinstance(item, dict) and item.get("role") == "user" and str(item.get("content", "")).strip()
            ]
            if _older_user_items:
                _older_joined = " | ".join(f'"{u[:120]}"' for u in _older_user_items[-6:])
                _summary_lines.append(f"Tidigare behovsanalys-spår före senaste 36 meddelanden: {_older_joined}")
        if _user_hist_items:
            _recent_trail = " -> ".join(f'"{u[:110]}"' for u in _user_hist_items[-6:])
            _summary_lines.append(f"Etablerade användarspår & svar i sessionen (redan delat): {_recent_trail}")
        if _assistant_hist_items:
            _recent_mentor = " | ".join(f'"{a[:110]}"' for a in _assistant_hist_items[-3:])
            _summary_lines.append(f"Senaste FALK-vinklar/frågor (gå vidare härifrån, upprepa ej): {_recent_mentor}")
        _summary_lines.append(f"Aktuell fas-läge: {next_stage} (användarturer: {user_turns})")
        _session_working_summary = "\n".join(_summary_lines)[:1200]

    system_prompt = build_falk_system_prompt(
        user_message=message,
        current_stage=next_stage,
        is_guest=is_guest,
        focus_sliders=focus_sliders,
        user_context_memories=memories,
        compass_summary=compass_summary,
        response_variant=response_variant,
        b2b_context=sanitized_b2b_context,
        session_mode=sanitized_session_mode,
        final_compass=final_compass_flag,
        is_new_session=(len(clean_history) == 0),
        user_name=_resolved_user_name,
        recent_assistant_messages=_recent_assistant_msgs,
        session_working_summary=_session_working_summary,
    )
    if _created_reminder:
        system_prompt += (
            "\n\n[SYSTEMBEKRÄFTELSE – PÅMINNELSE SKAPAD]\n"
            f"En påminnelse har nu sparats i användarens konto och schemalagts för push-notis:\n"
            f"- Innehåll: \"{_created_reminder.get('content', '')}\"\n"
            f"- Tidpunkt (svensk tid): {_created_reminder.get('local_time_label', '')}\n"
            "Bekräfta detta naturligt, lugnt och varmt i ditt svar som FALK. "
            "Säg INTE att du saknar förmåga att skapa påminnelser."
        )

    _ctx_ms = int((_chat_time.monotonic() - _t_ctx_start) * 1000)
    convo_messages = clean_history + [{"role": "user", "content": message}]
    _t_llm_start = _chat_time.monotonic()
    raw_reply = _call_llm(system_prompt, convo_messages)
    _llm_ms = int((_chat_time.monotonic() - _t_llm_start) * 1000)
    prev_assistant = next(
        (m.get("content") for m in reversed(clean_history) if m.get("role") == "assistant" and m.get("content")),
        None,
    )
    _t_gate_start = _chat_time.monotonic()
    final_reply = _apply_gate_filter(
        raw_reply,
        message,
        next_stage,
        system_prompt,
        is_guest=is_guest,
        previous_assistant_response=prev_assistant,
    )
    _gate_ms = int((_chat_time.monotonic() - _t_gate_start) * 1000)
    _t_persist_start = _chat_time.monotonic()

    conversation_id = data.get("conversation_id")
    edit_message_id = str(data.get("edit_message_id") or "").strip()
    saved_user_msg_id = None
    saved_falk_msg_id = None
    if supabase and not is_guest and auth_uid and not is_moderator_session:
        try:
            if not conversation_id:
                conv_res = supabase.table("conversations").insert({
                    "user_id": auth_uid,
                    "title": message[:60],
                    **({"is_compass_reflection": True} if _wheel else {}),
                }).execute()
                if conv_res.data:
                    conversation_id = conv_res.data[0].get("id")
                if _wheel and (not conversation_id or conv_res.data[0].get("is_compass_reflection") is not True):
                    raise RuntimeError("Kompassreflektionens status kunde inte bekräftas.")

            if edit_message_id and conversation_id:
                conv_msgs_res = (
                    supabase.table("messages")
                    .select("id, sender, content, created_at")
                    .eq("conversation_id", str(conversation_id).strip())
                    .eq("user_id", auth_uid)
                    .order("created_at", desc=False)
                    .execute()
                )
                ordered_msgs = sorted(
                    conv_msgs_res.data or [],
                    key=lambda m: (
                        m.get("created_at") or "",
                        0 if m.get("sender") == "user" else 1,
                        str(m.get("id") or ""),
                    ),
                )
                target_idx = next(
                    (i for i, m in enumerate(ordered_msgs) if str(m.get("id")) == edit_message_id),
                    None,
                )
                if target_idx is not None:
                    target_row = ordered_msgs[target_idx]
                    saved_user_msg_id = target_row.get("id")
                    supabase.table("messages").update({
                        "content": message,
                    }).eq("id", saved_user_msg_id).eq("user_id", auth_uid).execute()

                    after_rows = ordered_msgs[target_idx + 1:]
                    for after_row in after_rows:
                        after_id = after_row.get("id")
                        if after_id:
                            supabase.table("messages").delete().eq("id", after_id).eq("user_id", auth_uid).execute()

                    falk_res = supabase.table("messages").insert({
                        "user_id": auth_uid,
                        "conversation_id": conversation_id,
        "user_message_id": saved_user_msg_id,
        "assistant_message_id": saved_falk_msg_id,
                        "sender": "falk",
                        "content": final_reply,
                    }).execute()
                    if falk_res.data:
                        saved_falk_msg_id = falk_res.data[0].get("id")
                else:
                    msg_rows = [
                        {"user_id": auth_uid, "sender": "user", "content": message, "conversation_id": conversation_id},
                        {"user_id": auth_uid, "sender": "falk", "content": final_reply, "conversation_id": conversation_id},
                    ]
                    ins_res = supabase.table("messages").insert(msg_rows).execute()
                    if ins_res.data and len(ins_res.data) >= 2:
                        saved_user_msg_id = ins_res.data[0].get("id")
                        saved_falk_msg_id = ins_res.data[1].get("id")
            else:
                msg_rows = [
                    {"user_id": auth_uid, "sender": "user", "content": message},
                    {"user_id": auth_uid, "sender": "falk", "content": final_reply},
                ]
                if conversation_id:
                    msg_rows[0]["conversation_id"] = conversation_id
                    msg_rows[1]["conversation_id"] = conversation_id

                ins_res = supabase.table("messages").insert(msg_rows).execute()
                if ins_res.data and len(ins_res.data) >= 2:
                    saved_user_msg_id = ins_res.data[0].get("id")
                    saved_falk_msg_id = ins_res.data[1].get("id")
        except Exception as e:
            if _wheel:
                return jsonify({"status": "error", "message": "Kunde inte bekräfta att reflektionen sparades."}), 503
            logging.error(f"Kunde inte spara/uppdatera meddelanden i Supabase: {e}")
        if not _wheel:
            _maybe_store_continuity_vector(auth_uid, conversation_id, message)
            _sync_journal_and_memory(auth_uid, conversation_id, message, final_reply, next_stage)

    moderator_meta = None
    if is_moderator_session:
        final_reply, moderator_meta = _parse_moderator_reply_meta(final_reply)
        if isinstance(moderator_meta, dict):
            if mod_overlap_event:
                moderator_meta["overlap_event"] = mod_overlap_event
                moderator_meta["next_speaker"] = mod_overlap_event["selected_speaker"]
            elif not moderator_meta.get("next_speaker") and mod_next_speaker:
                moderator_meta["next_speaker"] = mod_next_speaker

    _persist_ms = int((_chat_time.monotonic() - _t_persist_start) * 1000)
    _total_ms = int((_chat_time.monotonic() - _t_chat_start) * 1000)
    logging.info(
        f"/api/chat timing tier={user_tier} stage={next_stage} "
        f"ctx={_ctx_ms}ms llm={_llm_ms}ms gate={_gate_ms}ms persist={_persist_ms}ms total={_total_ms}ms"
    )

    _breakthrough_meta = None if is_moderator_session else analyze_breakthrough_state(
        user_message=message if "message" in locals() else "",
        focus_sliders=focus_sliders if "focus_sliders" in locals() else None,
        active_stage=next_stage,
    )

    return jsonify({
        "status": "success",
        "reply": final_reply,
        "stage": next_stage,
        "variant": response_variant,
        "user_tier": user_tier,
        "conversation_id": conversation_id,
        "guest_remaining": guest_remaining,
        "suggested_goal": None if is_moderator_session else _extract_goal_suggestion(message if "message" in locals() else "", is_guest if "is_guest" in locals() else True),
        "reminder": _created_reminder,
        "moderator_meta": moderator_meta,
        "breakthrough": _breakthrough_meta,
    }), 200


@app.route("/api/message/variation", methods=["POST", "OPTIONS"])
def handle_message_variation():
    """
    Hanterar svarskarusellen i samma bubbla:
    - 'new_response' / 'regenerate' (Tillgänglig för Gäst + Premium)
    - 'longer' (Plus - Enbart Premium)
    - 'shorter' (Minus - Enbart Premium)
    """
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "regenerate")).lower()
    original_reply = str(data.get("message", "")).strip()
    user_prompt = str(data.get("user_message", "")).strip()

    auth_uid, _, is_premium = _resolve_auth_user()
    is_guest = auth_uid is None

    if action in ("longer", "deeper", "shorter", "concise") and (is_guest or not is_premium):
        return jsonify({
            "status": "error",
            "code": "PREMIUM_REQUIRED",
            "message": "Fördjupning (+) och komprimering (-) kräver FALK Premium.",
        }), 403

    check_target = user_prompt or original_reply
    if not check_target:
        return jsonify({"status": "error", "message": "Underlag för svarsvariation saknas."}), 400

    is_safe, refusal_text, flag_data = evaluate_safety_and_crisis(check_target, is_guest=is_guest)
    if not is_safe:
        return jsonify({
            "status": "success",
            "action": action,
            "variant": "safety_override",
            "reply": refusal_text,
            "flagged": True,
            "flag_data": flag_data,
        }), 200

    variant_map = {
        "new_response": "alternative",
        "regenerate": "alternative",
        "alternative": "alternative",
        "longer": "deeper",
        "deeper": "deeper",
        "shorter": "concise",
        "concise": "concise",
    }
    response_variant = variant_map.get(action, "alternative")
    focus_sliders = _normalize_focus_sliders(data.get("focus"))
    _, active_stage = state_machine.normalize_stage(data.get("stage", "PERSPEKTIV"))

    memories, compass_summary = ([], None)
    if not is_guest and auth_uid:
        memories, compass_summary = _fetch_user_continuity(auth_uid)

    _resolved_user_name = _resolve_user_display_name(
        auth_uid,
        is_guest,
        fallback_name=data.get("display_name"),
    )
    system_prompt = build_falk_system_prompt(
        user_message=check_target,
        current_stage=active_stage,
        is_guest=is_guest,
        focus_sliders=focus_sliders,
        user_context_memories=memories,
        compass_summary=compass_summary,
        response_variant=response_variant,
        user_name=_resolved_user_name,
    )

    context_input = (
        f"Användarens ursprungliga fråga: {user_prompt}\n"
        f"Tidigare FALK-svar att omformulera/justera: {original_reply}"
        if user_prompt
        else original_reply
    )
    variant_max_tokens = {"deeper": 1100, "concise": 320}.get(response_variant, 650)
    raw_reply = _call_llm(
        system_prompt,
        [{"role": "user", "content": context_input}],
        max_tokens=variant_max_tokens,
    )
    final_reply = _apply_gate_filter(
        raw_reply,
        check_target,
        active_stage,
        system_prompt,
        is_guest=is_guest,
        previous_assistant_response=original_reply,
    )

    return jsonify({
        "status": "success",
        "action": action,
        "variant": response_variant,
        "reply": final_reply,
    }), 200


def _sync_journal_and_memory(
    uid: str,
    conversation_id: Optional[str],
    user_message: str,
    assistant_reply: str,
    stage: str,
) -> None:
    """
    Uppdaterar användarens sessionskopplade kapitel i falk_compass_journal (ackumulerande syntes)
    och destillerar selektiva utvecklingsminnen i falk_memory (endast inloggade, ej småprat).
    """
    if not supabase or not uid:
        return

    from datetime import datetime as _dt, timezone as _tz
    import json as _json
    import re as _re

    clean_msg = (user_message or "").strip()
    clean_reply = (assistant_reply or "").strip()
    if not clean_msg:
        return

    # Ignorera rent småprat / korta hälsningar (Playbook Kap 10.4)
    trivial_phrases = {
        "hej", "hejsan", "hallå", "tja", "god morgon", "god kväll",
        "tack", "tack så mycket", "ok", "okej", "ja", "nej", "mm", "bra", "toppen",
    }
    norm_check = _re.sub(r"[.!?,\s]+$", "", clean_msg.lower())
    is_trivial = len(clean_msg) < 18 or norm_check in trivial_phrases

    existing_row = None
    prev_summary = ""
    prev_title = ""
    if conversation_id:
        try:
            existing = (
                supabase.table("falk_compass_journal")
                .select("id, chapter_number, chapter_title, summary")
                .eq("user_id", uid)
                .eq("conversation_id", conversation_id)
                .limit(1)
                .execute()
            )
            if existing.data:
                existing_row = existing.data[0]
                prev_summary = (existing_row.get("summary") or "").strip()
                prev_title = (existing_row.get("chapter_title") or "").strip()
        except Exception as e:
            logging.warning(f"Kunde inte läsa befintligt kapitel i falk_compass_journal: {e}")

    recent_memories: List[str] = []
    try:
        rmem = (
            supabase.table("falk_memory")
            .select("content")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(6)
            .execute()
        )
        if rmem.data:
            recent_memories = [(r.get("content") or "").strip() for r in rmem.data if r.get("content")]
    except Exception as e:
        logging.warning(f"Kunde inte hämta befintliga minnen för dedup: {e}")

    distilled = None
    if not is_trivial:
        distill_system = (
            "Du är Wayjs Continuity Engine för FALK (en lugn, vis mentor). "
            "Destillera samtalsutbytet till strukturerad JSON på svenska enligt Falk Bible Kap 7 & Playbook Kap 10. "
            "REGLER: "
            "1. Spara ALDRIG småprat, tillfälliga känslor utan riktning eller råa citat. "
            "2. 'chapter_title': En varm, konkret kapiteltitel på svenska (3–7 ord, inga citattecken). "
            "3. 'chapter_summary': Syntetisera den röda tråden i samtalet (2–3 lugna meningar, max 420 tecken). "
            "Om ett tidigare kapitelutkast finns, väv samman den nya fördjupningen med det befintliga utan att tappa kärnan. "
            "4. 'save_memory': true ENDAST om användaren uttryckt en tydlig värdering, livsriktning, återkommande mönster, "
            "viktigt beslut, lärdom eller milstolpe som är värdefull om 6 månader (och inte redan täcks av befintliga minnen). Annars false. "
            "5. 'memory_category': En av 'riktning', 'varderingar', 'monster', 'beslut', 'insikt', 'framsteg', 'utveckling'. "
            "6. 'memory_content': En koncis, icke-dömande mening på svenska (max 220 tecken) som beskriver användarens riktning eller insikt. "
            "Svara Uteslutande med giltig JSON med nycklarna: chapter_title, chapter_summary, save_memory, memory_category, memory_content."
        )
        distill_user = (
            f"Samtalsfas: {stage}\n"
            f"Befintlig kapiteltitel: {prev_title or '(nytt kapitel)'}\n"
            f"Befintligt kapitelutkast: {prev_summary or '(inget ännu)'}\n"
            f"Redan sparade minnen: {recent_memories[:4]}\n"
            f"Användarens meddelande: {clean_msg[:900]}\n"
            f"FALKs svar: {clean_reply[:900]}"
        )
        try:
            raw_json = _call_llm(
                distill_system,
                [{"role": "user", "content": distill_user}],
                max_tokens=700,
            )
            match = _re.search(r"\{.*\}", raw_json or "", _re.DOTALL)
            if match:
                parsed = _json.loads(match.group(0))
                if isinstance(parsed, dict):
                    distilled = parsed
        except Exception as e:
            logging.warning(f"AI-destillering av minne/journal föll tillbaka till säker standard: {e}")

    # 1. Compass Journal (1 ackumulerande kapitel per conversation_id -> ON DELETE CASCADE)
    if conversation_id:
        try:
            now_iso = _dt.now(_tz.utc).isoformat()
            if distilled and (distilled.get("chapter_summary") or "").strip():
                summary_text = str(distilled["chapter_summary"]).strip()[:480]
                ai_title = str(distilled.get("chapter_title") or "").strip().strip('"')[:80]
            else:
                fallback_core = clean_msg[:220]
                if prev_summary:
                    summary_text = f"{prev_summary[:240]} Vidare reflektion: {fallback_core}"[:480]
                else:
                    summary_text = f"Reflektion kring: {fallback_core}"[:480]
                ai_title = ""

            if existing_row:
                row_id = existing_row["id"]
                update_payload = {
                    "summary": summary_text,
                    "updated_at": now_iso,
                }
                if ai_title and (not prev_title or prev_title.startswith("Kapitel ") or len(prev_title) < 6):
                    update_payload["chapter_title"] = ai_title
                supabase.table("falk_compass_journal").update(update_payload).eq("id", row_id).eq("user_id", uid).execute()
            else:
                all_ch = (
                    supabase.table("falk_compass_journal")
                    .select("chapter_number")
                    .eq("user_id", uid)
                    .order("chapter_number", desc=True)
                    .limit(1)
                    .execute()
                )
                next_ch = (all_ch.data[0]["chapter_number"] + 1) if all_ch.data else 1
                title_text = ai_title or (clean_msg[:60] if len(clean_msg) >= 4 else f"Kapitel {next_ch}")
                supabase.table("falk_compass_journal").insert({
                    "user_id": uid,
                    "conversation_id": conversation_id,
                    "chapter_number": next_ch,
                    "chapter_title": title_text,
                    "summary": summary_text,
                    "updated_at": now_iso,
                }).execute()
        except Exception as e:
            logging.warning(f"Kunde inte synka falk_compass_journal: {e}")

    # 2. Selektivt långtidsminne (spara endast destillerad utveckling, aldrig småprat)
    if distilled and distilled.get("save_memory") is True:
        try:
            allowed_cats = {
                "riktning", "varderingar", "monster", "beslut", "insikt", "framsteg", "utveckling"
            }
            raw_cat = str(distilled.get("memory_category") or "utveckling").strip().lower()
            category = raw_cat if raw_cat in allowed_cats else "utveckling"
            mem_content = str(distilled.get("memory_content") or "").strip()[:300]

            if len(mem_content) >= 12:
                norm_new = mem_content.lower()
                is_dup = any(
                    norm_new == m.lower() or norm_new in m.lower() or m.lower() in norm_new
                    for m in recent_memories
                )
                if not is_dup:
                    supabase.table("falk_memory").insert({
                        "user_id": uid,
                        "category": category,
                        "content": mem_content,
                    }).execute()
        except Exception as e:
            logging.warning(f"Kunde inte synka falk_memory: {e}")


@app.route("/api/journal", methods=["GET", "OPTIONS"])
def get_compass_journal():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "message": "Autentisering krävs."}), 401
    if not supabase:
        return jsonify({"status": "error", "message": "Databas ej tillgänglig."}), 503
    try:
        res = (
            supabase.table("falk_compass_journal")
            .select("id, conversation_id, chapter_number, chapter_title, summary, created_at, updated_at")
            .eq("user_id", auth_uid)
            .order("chapter_number", desc=False)
            .execute()
        )
        return jsonify({"status": "success", "chapters": res.data or []}), 200
    except Exception as e:
        logging.error(f"Fel vid hämtning av falk_compass_journal: {e}")
        return jsonify({"status": "error", "message": "Kunde inte hämta journalen."}), 500


def _canonical_area_category(label: str) -> str:
    slug = (
        str(label or "")
        .strip()
        .lower()
        .replace("å", "a")
        .replace("ä", "a")
        .replace("ö", "o")
    )
    slug = "".join(ch if ch.isalnum() else "_" for ch in slug).strip("_")
    while "__" in slug:
        slug = slug.replace("__", "_")
    return f"profil:{slug}" if slug else "LONG_TERM"


def _resolve_area_category(raw_category: str, content: str = "") -> str:
    norm = str(raw_category or "").strip()
    if norm.startswith("profil:"):
        return norm
    for item in LIFE_DIMENSIONS:
        if item.lower() == norm.lower():
            return _canonical_area_category(item)
    lowered = f"{norm} {content}".lower()
    for item in LIFE_DIMENSIONS:
        if item.lower() in lowered:
            return _canonical_area_category(item)
    return norm or "LONG_TERM"


@app.route("/api/memories", methods=["GET", "POST", "OPTIONS"])
def get_user_memories():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "message": "Autentisering krävs."}), 401
    if not supabase:
        return jsonify({"status": "error", "message": "Databas ej tillgänglig."}), 503

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        clean_content = " ".join(str(data.get("content") or "").strip().split())
        if not clean_content:
            return jsonify({"status": "error", "message": "Innehåll saknas."}), 400
        if len(clean_content) > 2000:
            return jsonify({"status": "error", "message": "Texten är för lång."}), 400
        target_cat = _resolve_area_category(
            str(data.get("category") or data.get("area") or "LONG_TERM"),
            clean_content,
        )
        merge_existing = bool(data.get("merge", False))
        try:
            existing_res = (
                supabase.table("falk_memory")
                .select("id, category, content, created_at")
                .eq("user_id", auth_uid)
                .execute()
            )
            existing_rows = existing_res.data or []
            matched = next(
                (r for r in existing_rows if str(r.get("category") or "").strip() == target_cat),
                None,
            )
            if matched and matched.get("id"):
                prev_text = str(matched.get("content") or "").strip()
                if merge_existing and prev_text and prev_text.lower() != clean_content.lower():
                    if clean_content.lower() in prev_text.lower():
                        final_text = prev_text
                    elif prev_text.lower() in clean_content.lower():
                        final_text = clean_content
                    else:
                        final_text = f"{prev_text} | {clean_content}"
                else:
                    final_text = clean_content
                upd = (
                    supabase.table("falk_memory")
                    .update({"category": target_cat, "content": final_text})
                    .eq("id", matched["id"])
                    .eq("user_id", auth_uid)
                    .execute()
                )
                row_out = (upd.data or [matched])[0]
                return jsonify({"status": "success", "memory": row_out, "deduplicated": True}), 200

            ins = (
                supabase.table("falk_memory")
                .insert({
                    "user_id": auth_uid,
                    "category": target_cat,
                    "content": clean_content,
                })
                .execute()
            )
            row_out = (ins.data or [None])[0]
            return jsonify({"status": "success", "memory": row_out, "deduplicated": False}), 200
        except Exception as e:
            logging.error(f"Fel vid sparande av falk_memory: {e}")
            return jsonify({"status": "error", "message": "Kunde inte spara minnet."}), 500

    try:
        res = (
            supabase.table("falk_memory")
            .select("id, category, content, created_at")
            .eq("user_id", auth_uid)
            .order("created_at", desc=True)
            .limit(50)
            .execute()
        )
        return jsonify({"status": "success", "memories": res.data or []}), 200
    except Exception as e:
        logging.error(f"Fel vid hämtning av falk_memory: {e}")
        return jsonify({"status": "error", "message": "Kunde inte hämta minnen."}), 500


@app.route("/api/memories/<memory_id>", methods=["DELETE", "OPTIONS"])
def delete_user_memory(memory_id):
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "message": "Autentisering krävs."}), 401
    if not supabase:
        return jsonify({"status": "error", "message": "Databas ej tillgänglig."}), 503
    if not memory_id or len(memory_id) > 64:
        return jsonify({"status": "error", "message": "Ogiltigt minnes-ID."}), 400
    try:
        (
            supabase.table("falk_memory")
            .delete()
            .eq("id", memory_id)
            .eq("user_id", auth_uid)
            .execute()
        )
        return jsonify({"status": "success", "deleted_id": memory_id}), 200
    except Exception as e:
        logging.error(f"Fel vid radering av falk_memory {memory_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte ta bort minnet."}), 500


# ---------------------------------------------------------------------------
# BIBLIOTEK (15 ÖVNINGSKORT) & PDF-EXPORT
# ---------------------------------------------------------------------------
@app.route("/api/sessions/templates", methods=["GET", "OPTIONS"])
def get_compass_session_templates():
    if request.method == "OPTIONS":
        return "", 200
    items = [
        {"key": k, "title": v["title"], "goal": v["goal"], "durations": [15, 30, 60]}
        for k, v in COMPASS_SESSIONS.items()
    ]
    return jsonify({"status": "success", "sessions": items}), 200


@app.route("/api/library", methods=["GET", "OPTIONS"])
def api_get_library_cards():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, is_premium = _resolve_auth_user()
    if not auth_uid or not is_premium:
        return jsonify({
            "status": "error",
            "code": "PREMIUM_REQUIRED",
            "message": "Biblioteket kräver FALK Premium.",
        }), 403
    category = request.args.get("category")
    segment = (request.args.get("segment") or "b2c").strip().lower()
    if segment in ("b2b", "all"):
        cards = get_library_cards(category=category, segment=segment)
    else:
        segment = "b2c"
        cards = get_library_cards(category) if category else FALK_15_EXERCISE_CARDS
    return jsonify({"status": "success", "segment": segment, "count": len(cards), "cards": cards}), 200


@app.route("/api/conversations/<conv_id>/messages", methods=["GET", "OPTIONS"])
def get_conversation_messages(conv_id):
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "message": "Inloggning krävs."}), 401
    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500
    try:
        res = (
            supabase.table("messages")
            .select("id, sender, content, created_at")
            .eq("conversation_id", str(conv_id).strip())
            .eq("user_id", auth_uid)
            .order("created_at", desc=False)
            .execute()
        )
        rows = sorted(
            res.data or [],
            key=lambda m: (
                m.get("created_at") or "",
                0 if m.get("sender") == "user" else 1,
                str(m.get("id") or ""),
            ),
        )
        return jsonify({"status": "success", "messages": rows}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/export/pdf", methods=["POST", "OPTIONS"])
def export_session_pdf():
    if request.method == "OPTIONS":
        return "", 200

    import html as _html
    auth_uid, _, _ = _resolve_auth_user()
    data = request.get_json(silent=True) or {}
    conv_id = str(data.get("conversation_id") or data.get("session_id") or "").strip()
    raw_messages = data.get("messages") if isinstance(data.get("messages"), list) else []
    session_label = str(data.get("title") or conv_id or "Kompasssamtal med FALK").strip()

    if conv_id and not raw_messages:
        if not auth_uid or not supabase:
            return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs för att exportera sparad session."}), 401
        conv_res = (
            supabase.table("conversations")
            .select("id,title")
            .eq("id", conv_id)
            .eq("user_id", auth_uid)
            .execute()
        )
        if not conv_res.data:
            return jsonify({"status": "error", "code": "NOT_FOUND", "message": "Sessionen hittades inte."}), 404
        db_title = conv_res.data[0].get("title")
        if db_title:
            session_label = str(db_title).strip()
        msg_res = (
            supabase.table("messages")
            .select("sender,content")
            .eq("conversation_id", conv_id)
            .eq("user_id", auth_uid)
            .order("id", desc=False)
            .execute()
        )
        raw_messages = msg_res.data or []

    if not raw_messages:
        return jsonify({"status": "error", "code": "BAD_REQUEST", "message": "Inga meddelanden att exportera."}), 400

    sanitized_messages = [
        {
            "role": "assistant" if (m.get("sender") or m.get("role")) in ("falk", "assistant") else "user",
            "content": _html.escape(str(m.get("content", ""))),
        }
        for m in raw_messages
        if isinstance(m, dict) and str(m.get("content", "")).strip()
    ]
    if not sanitized_messages:
        return jsonify({"status": "error", "code": "BAD_REQUEST", "message": "Inga giltiga meddelanden att exportera."}), 400

    html_doc = generate_session_pdf_html(
        session_id=_html.escape(session_label),
        messages=sanitized_messages,
    )
    return Response(html_doc, mimetype="text/html; charset=utf-8")


# ---------------------------------------------------------------------------
# INSIKTER, MÅL, PÅMINNELSER, KOMPASSKALIBRERING & FEEDBACK
# ---------------------------------------------------------------------------
@app.route("/api/insights", methods=["GET", "POST", "DELETE", "OPTIONS"])
@app.route("/api/insights/<item_id>", methods=["DELETE", "OPTIONS"])
def handle_insights(item_id=None):
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, is_premium = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not is_premium:
        return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Insikter kräver FALK Premium."}), 403

    if request.method == "GET":
        res = (
            supabase.table("user_insights")
            .select("*")
            .eq("user_id", auth_uid)
            .order("created_at", desc=True)
            .execute()
        )
        return jsonify({"status": "success", "insights": res.data or []}), 200

    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            text = str(data.get("content") or data.get("text") or data.get("title", "")).strip()
            raw_type = str(data.get("type") or "insight").strip().lower()
            type_map = {"insikt": "insight", "reflektion": "reflection", "mönster": "pattern", "milstolpe": "milestone"}
            insight_type = type_map.get(raw_type, raw_type or "insight")
            source_context = str(data.get("source_context") or "").strip()
            session_id = str(data.get("session_id") or "").strip()
            if not text:
                return jsonify({"status": "error", "message": "Insiktstext saknas."}), 400

            recent = (
                supabase.table("user_insights")
                .select("*")
                .eq("user_id", auth_uid)
                .eq("content", text)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if recent.data:
                try:
                    created_dt = datetime.fromisoformat(recent.data[0]["created_at"].replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - created_dt).total_seconds() < 5:
                        return jsonify({"status": "success", "insight": recent.data[0]}), 200
                except Exception:
                    pass

            payload = {"user_id": auth_uid, "content": text, "type": insight_type}
            if source_context:
                payload["source_context"] = source_context
            if session_id:
                payload["session_id"] = session_id
            try:
                res = supabase.table("user_insights").insert(payload).execute()
                return jsonify({"status": "success", "insight": res.data[0] if res.data else payload}), 201
            except Exception as e:
                logging.warning(f"Första insert i user_insights misslyckades ({e}), testar fallback type='insight'")
                payload["type"] = "insight"
                payload.pop("session_id", None)
                res = supabase.table("user_insights").insert(payload).execute()
                return jsonify({"status": "success", "insight": res.data[0] if res.data else payload}), 201
    except Exception as e:
        print(f"[ERROR] /api/insights insert misslyckades: {e}", flush=True)
        return jsonify({"status": "error", "message": f"Kunde inte spara insikt: {str(e)}"}), 500

    if request.method == "DELETE":
        insight_id = item_id or request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
        if not insight_id:
            return jsonify({"status": "error", "message": "id saknas."}), 400
        supabase.table("user_insights").delete().eq("id", insight_id).eq("user_id", auth_uid).execute()
        return jsonify({"status": "success"}), 200


@app.route("/api/goals", methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])
def handle_goals():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, is_premium = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not is_premium:
        return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Mål kräver FALK Premium."}), 403

    if request.method == "GET":
        res = (
            supabase.table("user_goals")
            .select("*")
            .eq("user_id", auth_uid)
            .order("created_at", desc=True)
            .execute()
        )
        clean_goals = []
        for g in (res.data or []):
            raw_prog = g.get("progress")
            try:
                prog = max(0, min(100, int(raw_prog))) if raw_prog is not None else 0
            except (ValueError, TypeError):
                prog = 0
            title_val = str(g.get("title") or g.get("content") or "Namnlöst mål").strip()
            status_val = g.get("status") or ("completed" if prog >= 100 else "active")
            clean_goals.append({
                **g,
                "title": title_val,
                "area": str(g.get("area") or "Personlig utveckling").strip(),
                "progress": prog,
                "status": status_val,
            })
        return jsonify({"status": "success", "goals": clean_goals}), 200

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        title = str(data.get("title") or "Nytt mål").strip()
        area = str(data.get("area") or "Personlig utveckling").strip()
        try:
            progress = max(0, min(100, int(data.get("progress", 0))))
        except (ValueError, TypeError):
            progress = 0
        status = str(data.get("status") or ("completed" if progress >= 100 else "active")).strip()
        base_insert: Dict[str, Any] = {
            "user_id": auth_uid,
            "title": title,
            "area": area,
            "progress": progress,
            "status": status,
        }
        optional_fields: Dict[str, Any] = {}
        for opt_key in ("micro_step", "source_insight_id", "followup_due", "followup_status"):
            if opt_key in data and data.get(opt_key) not in (None, ""):
                optional_fields[opt_key] = str(data.get(opt_key)).strip()
        try:
            res = supabase.table("user_goals").insert({**base_insert, **optional_fields}).execute()
        except Exception as e:
            if not optional_fields:
                raise
            logging.warning(f"Insert i user_goals med loop-fält misslyckades ({e}), fallback till basfält")
            res = supabase.table("user_goals").insert(base_insert).execute()
        saved_goal = dict(res.data[0]) if res.data else dict(base_insert)
        for k, v in optional_fields.items():
            saved_goal.setdefault(k, v)
        return jsonify({"status": "success", "goal": saved_goal}), 201

    if request.method == "PATCH":
        data = request.get_json(silent=True) or {}
        goal_id = data.get("id")
        if not goal_id:
            return jsonify({"status": "error", "message": "id saknas."}), 400
        updates: Dict[str, Any] = {}
        next_prog: Optional[int] = None
        if "progress" in data:
            try:
                next_prog = max(0, min(100, int(data["progress"])))
            except (ValueError, TypeError):
                next_prog = 0
            updates["progress"] = next_prog
        if "title" in data:
            updates["title"] = str(data["title"]).strip()
        if "status" in data and data.get("status"):
            updates["status"] = str(data["status"]).strip()
        elif next_prog is not None:
            updates["status"] = "completed" if next_prog >= 100 else "active"

        opt_updates: Dict[str, Any] = {}
        for opt_key in ("micro_step", "followup_due", "followup_status"):
            if opt_key in data:
                opt_updates[opt_key] = data.get(opt_key)

        try:
            res = supabase.table("user_goals").update({**updates, **opt_updates}).eq("id", goal_id).eq("user_id", auth_uid).execute()
        except Exception as e:
            if not opt_updates:
                raise
            logging.warning(f"PATCH i user_goals med loop-fält misslyckades ({e}), fallback till basfält")
            res = supabase.table("user_goals").update(updates).eq("id", goal_id).eq("user_id", auth_uid).execute()
        patched_goal = dict(res.data[0]) if res.data else {"id": goal_id, **updates}
        for k, v in opt_updates.items():
            patched_goal.setdefault(k, v)
        return jsonify({"status": "success", "goal": patched_goal}), 200

    if request.method == "DELETE":
        goal_id = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
        if not goal_id:
            return jsonify({"status": "error", "message": "id saknas."}), 400
        supabase.table("user_goals").delete().eq("id", goal_id).eq("user_id", auth_uid).execute()
        return jsonify({"status": "success"}), 200


@app.route("/api/reminders", methods=["GET", "POST", "DELETE", "OPTIONS"])
@app.route("/api/reminders/<item_id>", methods=["DELETE", "OPTIONS"])
def handle_reminders(item_id=None):
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, is_premium = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not is_premium:
        return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Påminnelser kräver FALK Premium."}), 403

    if request.method == "GET":
        last_err = None
        for attempt in range(2):
            try:
                res = (
                    supabase.table("user_reminders")
                    .select("*")
                    .eq("user_id", auth_uid)
                    .order("created_at", desc=True)
                    .execute()
                )
                return jsonify({"status": "success", "reminders": res.data or []}), 200
            except Exception as e:
                last_err = e
                logging.warning(f"GET /api/reminders försök {attempt + 1} misslyckades: {e}")
                time.sleep(0.25)
        logging.error(f"GET /api/reminders slutligt fel: {last_err}")
        return jsonify({"status": "error", "message": "Kunde inte hämta påminnelser just nu."}), 503

    if request.method == "POST":
        try:
            data = request.get_json(silent=True) or {}
            content = str(data.get("content") or data.get("text") or data.get("title", "")).strip()
            freq = str(data.get("frequency") or "daily").strip() or "daily"
            raw_remind = data.get("remind_at") or data.get("reminder_at")
            remind_at = str(raw_remind).strip() if raw_remind not in (None, "", "null", "None") else None
            if not content:
                return jsonify({"status": "error", "message": "Påminnelsetext saknas."}), 400

            recent = (
                supabase.table("user_reminders")
                .select("*")
                .eq("user_id", auth_uid)
                .eq("content", content)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if recent.data:
                try:
                    created_dt = datetime.fromisoformat(recent.data[0]["created_at"].replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - created_dt).total_seconds() < 5:
                        return jsonify({"status": "success", "reminder": recent.data[0]}), 200
                except Exception:
                    pass

            payload: Dict[str, Any] = {"user_id": auth_uid, "content": content, "frequency": freq}
            if remind_at:
                payload["remind_at"] = remind_at
                payload["reminder_at"] = remind_at
            try:
                res = supabase.table("user_reminders").insert(payload).execute()
                return jsonify({"status": "success", "reminder": res.data[0] if res.data else payload}), 201
            except Exception as e:
                logging.warning(f"Första insert i user_reminders misslyckades ({e}), testar minimal payload")
                minimal_payload: Dict[str, Any] = {"user_id": auth_uid, "content": content, "frequency": freq}
                res = supabase.table("user_reminders").insert(minimal_payload).execute()
                return jsonify({"status": "success", "reminder": res.data[0] if res.data else minimal_payload}), 201
        except Exception as e:
            print(f"[ERROR] /api/reminders insert misslyckades: {e}", flush=True)
            return jsonify({"status": "error", "message": f"Kunde inte spara påminnelse: {str(e)}"}), 500

    if request.method == "DELETE":
        rem_id = item_id or request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
        if not rem_id:
            return jsonify({"status": "error", "message": "id saknas."}), 400
        supabase.table("user_reminders").delete().eq("id", rem_id).eq("user_id", auth_uid).execute()
        return jsonify({"status": "success"}), 200


def _sync_calibration_to_memory_areas(db_client, user_id: str, scores: dict, segment: str = "b2c"):
    if not db_client or not user_id or not isinstance(scores, dict) or not scores:
        return
    try:
        area_map = {
            "Personlig": ("Identitet", "Personlig kompass"),
            "personal": ("Identitet", "Personlig kompass"),
            "Relation": ("Relationer", "Relationskompass"),
            "relation": ("Relationer", "Relationskompass"),
            "Arbete": ("Drivkrafter", "Arbetskompass"),
            "work": ("Drivkrafter", "Arbetskompass"),
            "Liv": ("Livsåskådning", "Livskompass"),
            "life": ("Livsåskådning", "Livskompass"),
            "Hälsa & Träning": ("Behov", "Hälsa & Träning"),
            "Jobb & Karriär": ("Drivkrafter", "Jobb & Karriär"),
            "Finans": ("Beteenden", "Finans"),
            "Spiritualitet": ("Livsåskådning", "Spiritualitet"),
            "Intim relation": ("Relationer", "Intim relation"),
            "Personlig utveckling": ("Förmågor", "Personlig utveckling"),
            "Ägodelar": ("Beteenden", "Ägodelar"),
            "Familj": ("Relationer", "Familj"),
        }
        grouped: dict[str, list[str]] = {}
        for key, val in scores.items():
            mapping = area_map.get(str(key))
            if not mapping:
                continue
            target_label, display_name = mapping
            cat_key = _canonical_area_category(target_label)
            grouped.setdefault(cat_key, []).append(f"{display_name}: {val}%")

        existing_res = (
            db_client.table("falk_memory")
            .select("id, category, content")
            .eq("user_id", user_id)
            .execute()
        )
        existing_rows = existing_res.data or []
        by_cat = {str(r.get("category") or "").strip(): r for r in existing_rows}

        for cat_key, items in grouped.items():
            summary_part = f"Kalibrerat nuläge ({segment.upper()}) — " + ", ".join(items)
            existing = by_cat.get(cat_key)
            if existing and existing.get("id"):
                prev = str(existing.get("content") or "").strip()
                base_prev = prev.split(" | Kalibrerat nuläge (")[0].strip()
                merged = f"{base_prev} | {summary_part}" if base_prev and summary_part not in base_prev else summary_part
                db_client.table("falk_memory").update({"content": merged}).eq("id", existing["id"]).eq("user_id", user_id).execute()
            else:
                db_client.table("falk_memory").insert({
                    "user_id": user_id,
                    "category": cat_key,
                    "content": summary_part,
                }).execute()
    except Exception as e:
        logging.warning(f"Kunde inte synka kalibrering till falk_memory: {e}")


@app.route("/api/calibration", methods=["GET", "POST", "OPTIONS"])
def handle_calibration():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, is_premium = _resolve_auth_user()
    def _sanitize_scores(raw_scores):
        if not isinstance(raw_scores, dict):
            return {}
        cleaned = {}
        for k, v in raw_scores.items():
            try:
                num = float(v)
                if num == num:  # ej NaN
                    cleaned[str(k)] = max(0, min(100, round(num)))
            except (ValueError, TypeError):
                continue
        return cleaned

    req_data = request.get_json(silent=True) or {}
    segment = (request.args.get("segment") or req_data.get("segment") or "b2c").strip().lower()

    if segment == "b2b":
        valid_b2b_keys = {c["key"] for c in B2B_COMPASSES}

        def _sanitize_b2b_scores(raw_scores):
            if not isinstance(raw_scores, dict):
                return {}
            cleaned = {}
            for k, v in raw_scores.items():
                key = str(k).strip()
                if key not in valid_b2b_keys:
                    continue
                try:
                    num = float(v)
                    if num == num:
                        cleaned[key] = round(max(1.0, min(10.0, num)), 2)
                except (ValueError, TypeError):
                    continue
            return cleaned

        if request.method == "GET":
            b2b_compasses = get_b2b_compasses()
            if not auth_uid or not supabase:
                return jsonify({
                    "status": "success",
                    "segment": "b2b",
                    "b2b_compasses": b2b_compasses,
                    "calibrations": [],
                }), 200
            b2b_rows = []
            try:
                r = (
                    supabase.table("compass_scores")
                    .select("*")
                    .eq("user_id", auth_uid)
                    .order("created_at", desc=True)
                    .limit(30)
                    .execute()
                )
                for item in (r.data or []):
                    clean_b2b = _sanitize_b2b_scores(item.get("scores"))
                    if clean_b2b:
                        b2b_rows.append({**item, "scores": clean_b2b})
            except Exception as e:
                logging.warning(f"Kunde inte läsa B2B-kompasser för {auth_uid}: {e}")
            return jsonify({
                "status": "success",
                "segment": "b2b",
                "b2b_compasses": b2b_compasses,
                "calibrations": b2b_rows[:30],
            }), 200

        b2b_scores = _sanitize_b2b_scores(req_data.get("scores", {}))
        if not b2b_scores:
            return jsonify({"status": "error", "message": "Inga giltiga B2B-kompassvärden angavs."}), 400
        if auth_uid and supabase:
            try:
                res = supabase.table("compass_scores").insert({
                    "user_id": auth_uid,
                    "scores": b2b_scores,
                }).execute()
                _sync_calibration_to_memory_areas(supabase, auth_uid, b2b_scores, segment="b2b")
                return jsonify({"status": "success", "segment": "b2b", "data": res.data}), 200
            except Exception as e:
                logging.error(f"Kunde inte spara B2B-kompasskalibrering: {e}")
                return jsonify({"status": "error", "message": str(e)}), 500
        return jsonify({
            "status": "success",
            "segment": "b2b",
            "message": "B2B-kalibrering mottagen lokalt.",
            "data": b2b_scores,
        }), 200

    if request.method == "GET":
        if not auth_uid or not supabase:
            return jsonify({"status": "success", "calibrations": []}), 200
        if not is_premium:
            return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Min utveckling kräver FALK Premium."}), 403
        rows = []
        for tbl in ("compass_scores", "compass_calibrations"):
            try:
                r = (
                    supabase.table(tbl)
                    .select("*")
                    .eq("user_id", auth_uid)
                    .order("created_at", desc=True)
                    .limit(30)
                    .execute()
                )
                for item in (r.data or []):
                    clean_s = _sanitize_scores(item.get("scores"))
                    if clean_s:
                        rows.append({**item, "scores": clean_s})
            except Exception as e:
                logging.warning(f"Kunde inte läsa {tbl} för {auth_uid}: {e}")
        rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return jsonify({"status": "success", "calibrations": rows[:30]}), 200

    data = req_data
    scores = _sanitize_scores(data.get("scores", {}))
    if auth_uid and supabase:
        try:
            res = supabase.table("compass_scores").insert({
                "user_id": auth_uid,
                "scores": scores,
            }).execute()
            _sync_calibration_to_memory_areas(supabase, auth_uid, scores, segment="b2c")
            return jsonify({"status": "success", "data": res.data}), 200
        except Exception as e:
            logging.error(f"Kunde inte spara kompasskalibrering: {e}")
            return jsonify({"status": "error", "message": str(e)}), 500

    return jsonify({"status": "success", "message": "Gästkalibrering mottagen lokalt.", "data": scores}), 200


@app.route("/api/feedback", methods=["POST", "OPTIONS"])
def handle_feedback():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, _ = _resolve_auth_user()
    data = request.get_json(silent=True) or {}
    raw_rating = str(data.get("rating") or "").strip().lower()
    raw_sentiment = str(data.get("sentiment") or "").strip().lower()
    if raw_rating in ("up", "positive", "positiv"):
        rating = "up"
    elif raw_rating in ("down", "negative", "negativ", "förbättring", "forbattring"):
        rating = "down"
    elif raw_sentiment in ("positive", "positiv"):
        rating = "up"
    elif raw_sentiment in ("negative", "negativ"):
        rating = "down"
    else:
        rating = raw_rating or None

    msg_id = data.get("message_id")
    session_id = data.get("session_id")
    raw_inc = data.get("include_context")
    if isinstance(raw_inc, bool):
        include_ctx = raw_inc
    elif isinstance(raw_inc, str) and raw_inc.strip().lower() in ("true", "1", "yes"):
        include_ctx = True
    elif isinstance(raw_inc, str) and raw_inc.strip().lower() in ("false", "0", "no"):
        include_ctx = False
    else:
        include_ctx = None

    raw_excerpt = str(data.get("message_excerpt") or data.get("message_content") or "").strip()[:300]
    if include_ctx is False:
        excerpt = ""
    elif include_ctx is True:
        excerpt = raw_excerpt
    else:
        excerpt = raw_excerpt if data.get("message_excerpt") is not None else ""
    text = str(data.get("comment") if data.get("comment") is not None else data.get("feedback_text", "")).strip()

    uuid_re = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
    valid_msg_id = str(msg_id).strip() if isinstance(msg_id, str) and uuid_re.match(msg_id.strip()) else None

    if supabase:
        mf_payload: Dict[str, Any] = {
            "rating": rating,
            "feedback_text": text or None,
        }
        if auth_uid:
            mf_payload["user_id"] = auth_uid
        if valid_msg_id:
            mf_payload["message_id"] = valid_msg_id

        try:
            supabase.table("message_feedback").insert(mf_payload).execute()
        except Exception as e_mf:
            logging.warning(f"Första insert till message_feedback misslyckades, provar utan message_id: {e_mf}")
            fallback_payload = {k: v for k, v in mf_payload.items() if k != "message_id"}
            try:
                supabase.table("message_feedback").insert(fallback_payload).execute()
            except Exception as e_mf2:
                logging.error(f"Kunde inte spara feedback i message_feedback: {e_mf2}")

        try:
            supabase.table("falk_system_logs").insert({
                "event_type": "user_feedback",
                "user_id": auth_uid,
                "details": {
                    "message_id": msg_id,
                    "session_id": session_id,
                    "rating": rating,
                    "feedback_text": text,
                    "include_context": include_ctx,
                    "message_excerpt": excerpt,
                },
            }).execute()
        except Exception as e:
            logging.error(f"Kunde inte logga feedback i falk_system_logs: {e}")

    return jsonify({"status": "success", "message": "Feedback mottagen."}), 200



def _sync_goal_progress_from_checklist(auth_uid: str, checklist_id: str) -> Optional[Dict[str, Any]]:
    if not supabase or not auth_uid or not checklist_id:
        return None
    try:
        chk_res = (
            supabase.table("goal_checklists")
            .select("id, goal_id, sync_goal_progress")
            .eq("id", checklist_id)
            .eq("user_id", auth_uid)
            .limit(1)
            .execute()
        )
        if not chk_res.data:
            return None
        chk = chk_res.data[0]
        goal_id = chk.get("goal_id")
        if not goal_id or chk.get("sync_goal_progress") is False:
            return None
        items_res = (
            supabase.table("goal_checklist_items")
            .select("id, is_completed")
            .eq("checklist_id", checklist_id)
            .eq("user_id", auth_uid)
            .execute()
        )
        items = items_res.data or []
        if not items:
            return None
        done_count = sum(1 for it in items if bool(it.get("is_completed")))
        computed_prog = max(0, min(100, round((done_count / len(items)) * 100)))
        next_status = "completed" if computed_prog >= 100 else "active"
        upd_res = (
            supabase.table("user_goals")
            .update({"progress": computed_prog, "status": next_status})
            .eq("id", goal_id)
            .eq("user_id", auth_uid)
            .execute()
        )
        if upd_res.data:
            return upd_res.data[0]
        return {"id": goal_id, "progress": computed_prog, "status": next_status}
    except Exception as e:
        logging.warning(f"Kunde inte synka målframsteg från checklista: {e}")
        return None



def _classify_buyer_profile(raw_buyer_type: str, summary: str, coaching_format: str) -> str:
    norm = str(raw_buyer_type or "").strip().lower()
    if norm in ("logical", "logisk"):
        return "logical"
    if norm in ("emotional", "emotionell"):
        return "emotional"
    text = f"{summary} {coaching_format}".lower()
    logical_cues = ("struktur", "analys", "plan", "mål", "mätbar", "kriterier", "steg", "budget", "roi", "beslut", "jämför")
    emotional_cues = ("känsla", "känner", "oro", "trygghet", "relation", "hjärta", "stöd", "närhet", "rädd", "trött", "längtar")
    log_score = sum(1 for w in logical_cues if w in text)
    emo_score = sum(1 for w in emotional_cues if w in text)
    return "emotional" if emo_score > log_score else "logical"


def _deliver_consultation_to_support(payload: Dict[str, Any]) -> tuple[bool, str]:
    recipient = "support@wayjs.com"
    webhook_url = str(os.environ.get("CONSULTATION_WEBHOOK_URL") or "").strip()
    if webhook_url:
        try:
            resp = requests.post(
                webhook_url,
                json={"to": recipient, "consultation": payload},
                timeout=10,
            )
            if 200 <= resp.status_code < 300:
                return True, ""
            logging.error(f"Konsultations-webhook misslyckades med status {resp.status_code}")
            return False, "Kunde inte skicka konsultationsförfrågan just nu. Försök igen senare."
        except Exception as exc:
            logging.error(f"Fel vid anrop till CONSULTATION_WEBHOOK_URL: {exc}")
            return False, "Kunde inte skicka konsultationsförfrågan just nu. Försök igen senare."

    smtp_host = str(os.environ.get("SMTP_HOST") or "").strip()
    if smtp_host:
        try:
            import smtplib
            from email.message import EmailMessage

            smtp_port = int(os.environ.get("SMTP_PORT") or "587")
            smtp_user = str(os.environ.get("SMTP_USER") or "").strip()
            smtp_pass = str(os.environ.get("SMTP_PASSWORD") or "").strip()
            sender = str(os.environ.get("SMTP_FROM") or smtp_user or recipient).strip()

            msg = EmailMessage()
            msg["Subject"] = f"Ny konsultationsförfrågan ({payload.get('coaching_format', '1-on-1')}) - {payload.get('name')}"
            msg["From"] = sender
            msg["To"] = recipient
            body_lines = [
                f"Namn: {payload.get('name')}",
                f"E-post: {payload.get('email') or '-'}",
                f"Telefon: {payload.get('phone') or '-'}",
                f"Önskad kontaktväg: {payload.get('preferred_contact')}",
                f"Coachingformat: {payload.get('coaching_format')}",
                f"Köparprofil: {payload.get('buyer_profile')}",
                f"Sessionssammanfattning (valfri): {payload.get('session_summary') or 'Ingen sammanfattning angiven'}",
            ]
            msg.set_content("\n".join(body_lines))

            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                server.starttls()
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
            return True, ""
        except Exception as exc:
            logging.error(f"Fel vid SMTP-utskick för konsultation: {exc}")
            return False, "Kunde inte skicka e-post till support@wayjs.com just nu. Försök igen senare."

    return False, "E-post- eller webhooktjänst för konsultationsutskick är inte konfigurerad i miljön (CONSULTATION_WEBHOOK_URL eller SMTP_HOST saknas)."


@app.route("/api/consultation", methods=["POST", "OPTIONS"])
def handle_consultation():
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    email = str(data.get("email") or "").strip()
    phone = str(data.get("phone") or "").strip()
    preferred_contact = str(data.get("preferred_contact") or "").strip().lower()
    coaching_format = str(data.get("coaching_format") or "1-on-1").strip()
    session_summary = str(data.get("session_summary") or "").strip()
    buyer_profile = _classify_buyer_profile(
        str(data.get("buyer_profile") or data.get("buyer_type") or ""),
        session_summary,
        coaching_format,
    )

    if preferred_contact in ("telefon", "phone", "tel"):
        preferred_contact = "phone"
    elif preferred_contact in ("e-post", "epost", "email", "mail"):
        preferred_contact = "email"

    if not name:
        return jsonify({"status": "error", "message": "Namn är obligatoriskt."}), 400
    if not email and not phone:
        return jsonify({"status": "error", "message": "Ange minst e-postadress eller telefonnummer."}), 400
    if preferred_contact not in ("email", "phone"):
        return jsonify({"status": "error", "message": "Ange hur du helst vill bli kontaktad (e-post eller telefon)."}), 400
    if preferred_contact == "phone" and not phone:
        return jsonify({"status": "error", "message": "Telefonnummer är obligatoriskt när du vill bli kontaktad via telefon."}), 400

    clean_payload = {
        "name": name[:160],
        "email": email[:160],
        "phone": phone[:60],
        "preferred_contact": preferred_contact,
        "coaching_format": coaching_format[:60] or "1-on-1",
        "buyer_profile": buyer_profile,
        "session_summary": session_summary[:2500],
        "recipient": "support@wayjs.com",
    }

    sent, err_msg = _deliver_consultation_to_support(clean_payload)
    if not sent:
        return jsonify({"status": "error", "message": err_msg}), 503

    return jsonify({
        "status": "success",
        "message": "Din konsultationsförfrågan har skickats till support@wayjs.com.",
        "buyer_profile": buyer_profile,
    }), 200

@app.route("/api/checklists", methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])
@app.route("/api/checklists/<checklist_id>", methods=["GET", "PATCH", "DELETE", "OPTIONS"])
def handle_checklists(checklist_id: Optional[str] = None):
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, is_premium = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not is_premium:
        return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Checklistor kräver FALK Premium."}), 403

    try:
        if request.method == "GET":
            q = supabase.table("goal_checklists").select("*").eq("user_id", auth_uid)
            if checklist_id:
                q = q.eq("id", checklist_id)
            c_res = q.order("sort_order", desc=False).order("created_at", desc=False).execute()
            checklists = c_res.data or []
            c_ids = [str(c.get("id")) for c in checklists if c.get("id")]
            items_by_checklist: Dict[str, List[Dict[str, Any]]] = {cid: [] for cid in c_ids}
            if c_ids:
                i_res = (
                    supabase.table("goal_checklist_items")
                    .select("*")
                    .eq("user_id", auth_uid)
                    .in_("checklist_id", c_ids)
                    .order("sort_order", desc=False)
                    .order("created_at", desc=False)
                    .execute()
                )
                for it in (i_res.data or []):
                    cid = str(it.get("checklist_id") or "")
                    if cid in items_by_checklist:
                        items_by_checklist[cid].append(it)
            enriched = []
            for c in checklists:
                cid = str(c.get("id") or "")
                c_items = items_by_checklist.get(cid, [])
                done_cnt = sum(1 for x in c_items if bool(x.get("is_completed")))
                pct = round((done_cnt / len(c_items)) * 100) if c_items else 0
                enriched.append({
                    **c,
                    "items": c_items,
                    "completed_count": done_cnt,
                    "total_count": len(c_items),
                    "completion_percent": pct,
                })
            return jsonify({"status": "success", "checklists": enriched}), 200

        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            title = str(data.get("title") or "Ny checklista").strip()
            if not title:
                return jsonify({"status": "error", "message": "Titel saknas."}), 400
            goal_id = str(data.get("goal_id") or "").strip() or None
            area = str(data.get("area") or "Personlig utveckling").strip()
            sync_goal_progress = bool(data.get("sync_goal_progress", True))
            sort_order = int(data.get("sort_order") or 0)
            row = {
                "user_id": auth_uid,
                "goal_id": goal_id,
                "title": title,
                "area": area,
                "sync_goal_progress": sync_goal_progress,
                "sort_order": sort_order,
            }
            res = None
            for _attempt in range(3):
                try:
                    res = supabase.table("goal_checklists").insert(row).execute()
                    break
                except Exception as _e_retry:
                    if "11" in str(_e_retry) or "temporarily unavailable" in str(_e_retry).lower():
                        import time
                        time.sleep(0.15)
                        continue
                    raise
            if res is None:
                res = supabase.table("goal_checklists").insert(row).execute()
            created = res.data[0] if res.data else row
            initial_items = data.get("items") if isinstance(data.get("items"), list) else []
            created_items = []
            for idx, raw_item in enumerate(initial_items):
                item_title = str(raw_item.get("title") if isinstance(raw_item, dict) else raw_item or "").strip()
                if not item_title:
                    continue
                item_row = {
                    "checklist_id": created.get("id"),
                    "user_id": auth_uid,
                    "title": item_title,
                    "note": str(raw_item.get("note") or "").strip() if isinstance(raw_item, dict) else None,
                    "due_label": str(raw_item.get("due_label") or "").strip() if isinstance(raw_item, dict) else None,
                    "is_completed": bool(raw_item.get("is_completed", False)) if isinstance(raw_item, dict) else False,
                    "sort_order": idx,
                }
                ir = supabase.table("goal_checklist_items").insert(item_row).execute()
                if ir.data:
                    created_items.append(ir.data[0])
            synced_goal = _sync_goal_progress_from_checklist(auth_uid, str(created.get("id") or ""))
            return jsonify({
                "status": "success",
                "checklist": {**created, "items": created_items},
                "synced_goal": synced_goal,
            }), 201

        if request.method == "PATCH":
            data = request.get_json(silent=True) or {}
            target_id = checklist_id or data.get("id")
            if not target_id:
                return jsonify({"status": "error", "message": "id saknas."}), 400
            updates: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
            if "title" in data and str(data.get("title") or "").strip():
                updates["title"] = str(data["title"]).strip()
            if "area" in data and str(data.get("area") or "").strip():
                updates["area"] = str(data["area"]).strip()
            if "goal_id" in data:
                updates["goal_id"] = str(data["goal_id"] or "").strip() or None
            if "sync_goal_progress" in data:
                updates["sync_goal_progress"] = bool(data["sync_goal_progress"])
            if "sort_order" in data:
                updates["sort_order"] = int(data["sort_order"])
            res = supabase.table("goal_checklists").update(updates).eq("id", target_id).eq("user_id", auth_uid).execute()
            synced_goal = _sync_goal_progress_from_checklist(auth_uid, str(target_id))
            return jsonify({
                "status": "success",
                "checklist": res.data[0] if res.data else {"id": target_id, **updates},
                "synced_goal": synced_goal,
            }), 200

        if request.method == "DELETE":
            target_id = checklist_id or request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
            if not target_id:
                return jsonify({"status": "error", "message": "id saknas."}), 400
            supabase.table("goal_checklist_items").delete().eq("checklist_id", target_id).eq("user_id", auth_uid).execute()
            supabase.table("goal_checklists").delete().eq("id", target_id).eq("user_id", auth_uid).execute()
            return jsonify({"status": "success"}), 200
    except Exception as e:
        logging.error(f"Fel i /api/checklists: {e}")
        return jsonify({"status": "error", "message": f"Kunde inte hantera checklista: {str(e)}"}), 500


@app.route("/api/checklists/items", methods=["POST", "PATCH", "DELETE", "OPTIONS"])
@app.route("/api/checklists/items/<item_id>", methods=["PATCH", "DELETE", "OPTIONS"])
def handle_checklist_items(item_id: Optional[str] = None):
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, is_premium = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not is_premium:
        return jsonify({"status": "error", "code": "PREMIUM_REQUIRED", "message": "Checklistor kräver FALK Premium."}), 403

    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            checklist_id = str(data.get("checklist_id") or "").strip()
            title = str(data.get("title") or "").strip()
            if not checklist_id or not title:
                return jsonify({"status": "error", "message": "checklist_id och title krävs."}), 400
            chk_verify = (
                supabase.table("goal_checklists")
                .select("id")
                .eq("id", checklist_id)
                .eq("user_id", auth_uid)
                .limit(1)
                .execute()
            )
            if not chk_verify.data:
                return jsonify({"status": "error", "message": "Checklista hittades inte."}), 404
            row = {
                "checklist_id": checklist_id,
                "user_id": auth_uid,
                "title": title,
                "note": str(data.get("note") or "").strip() or None,
                "due_label": str(data.get("due_label") or "").strip() or None,
                "is_completed": bool(data.get("is_completed", False)),
                "completed_at": datetime.now(timezone.utc).isoformat() if bool(data.get("is_completed", False)) else None,
                "sort_order": int(data.get("sort_order") or 0),
            }
            res = supabase.table("goal_checklist_items").insert(row).execute()
            created_item = res.data[0] if res.data else row
            synced_goal = _sync_goal_progress_from_checklist(auth_uid, checklist_id)
            return jsonify({"status": "success", "item": created_item, "synced_goal": synced_goal}), 201

        if request.method == "PATCH":
            data = request.get_json(silent=True) or {}
            target_item_id = item_id or data.get("id")
            if not target_item_id:
                return jsonify({"status": "error", "message": "id saknas."}), 400
            existing_res = (
                supabase.table("goal_checklist_items")
                .select("*")
                .eq("id", target_item_id)
                .eq("user_id", auth_uid)
                .limit(1)
                .execute()
            )
            if not existing_res.data:
                return jsonify({"status": "error", "message": "Punkt hittades inte."}), 404
            existing_item = existing_res.data[0]
            checklist_id = str(existing_item.get("checklist_id") or "")
            updates: Dict[str, Any] = {}
            if "title" in data and str(data.get("title") or "").strip():
                updates["title"] = str(data["title"]).strip()
            if "note" in data:
                updates["note"] = str(data.get("note") or "").strip() or None
            if "due_label" in data:
                updates["due_label"] = str(data.get("due_label") or "").strip() or None
            if "sort_order" in data:
                updates["sort_order"] = int(data["sort_order"])
            if "is_completed" in data:
                done_flag = bool(data["is_completed"])
                updates["is_completed"] = done_flag
                updates["completed_at"] = datetime.now(timezone.utc).isoformat() if done_flag else None
            res = supabase.table("goal_checklist_items").update(updates).eq("id", target_item_id).eq("user_id", auth_uid).execute()
            synced_goal = _sync_goal_progress_from_checklist(auth_uid, checklist_id)
            return jsonify({
                "status": "success",
                "item": res.data[0] if res.data else {**existing_item, **updates},
                "synced_goal": synced_goal,
            }), 200

        if request.method == "DELETE":
            target_item_id = item_id or request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
            if not target_item_id:
                return jsonify({"status": "error", "message": "id saknas."}), 400
            existing_res = (
                supabase.table("goal_checklist_items")
                .select("id, checklist_id")
                .eq("id", target_item_id)
                .eq("user_id", auth_uid)
                .limit(1)
                .execute()
            )
            checklist_id = str((existing_res.data[0] if existing_res.data else {}).get("checklist_id") or "")
            supabase.table("goal_checklist_items").delete().eq("id", target_item_id).eq("user_id", auth_uid).execute()
            synced_goal = _sync_goal_progress_from_checklist(auth_uid, checklist_id) if checklist_id else None
            return jsonify({"status": "success", "synced_goal": synced_goal}), 200
    except Exception as e:
        logging.error(f"Fel i /api/checklists/items: {e}")
        return jsonify({"status": "error", "message": f"Kunde inte uppdatera checklista-punkt: {str(e)}"}), 500


# ---------------------------------------------------------------------------
# GDPR: KOMPLETT DATAEXPORT & PERMANENT RADERING AV KONTO + ALL DATA
# ---------------------------------------------------------------------------
@app.route("/api/user/export", methods=["GET"])
def export_user_data():
    auth_uid, email, _ = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs för GDPR-export."}), 401

    export_payload: Dict[str, Any] = {
        "user_id": auth_uid,
        "email": email,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "profile": {},
        "compass_scores": [],
        "compass_calibrations": [],
        "compass_state": {},
        "conversations": [],
        "messages": [],
        "message_feedback": [],
        "insights": [],
        "goals": [],
        "checklists": [],
        "reminders": [],
        "promo_redemptions": [],
        "organization_members": [],
        "compass_journal": [],
        "falk_memory": [],
        "memory_vectors": [],
    }
    try:
        prof = supabase.table("user_profiles").select("*").eq("id", auth_uid).execute()
        if not prof.data:
            prof = supabase.table("user_profiles").select("*").eq("user_id", auth_uid).execute()
        comp = supabase.table("compass_scores").select("*").eq("user_id", auth_uid).execute()
        cals = supabase.table("compass_calibrations").select("*").eq("user_id", auth_uid).execute()
        cstate = supabase.table("user_compass_states").select("*").eq("user_id", auth_uid).execute()
        convs = supabase.table("conversations").select("*").eq("user_id", auth_uid).execute()
        msgs = supabase.table("messages").select("*").eq("user_id", auth_uid).execute()
        fb = supabase.table("message_feedback").select("*").eq("user_id", auth_uid).execute()
        ins = supabase.table("user_insights").select("*").eq("user_id", auth_uid).execute()
        goals = supabase.table("user_goals").select("*").eq("user_id", auth_uid).execute()
        rems = supabase.table("user_reminders").select("*").eq("user_id", auth_uid).execute()
        promos = supabase.table("promo_redemptions").select("*").eq("user_id", auth_uid).execute()
        org_members = supabase.table("organization_members").select("*").eq("user_id", auth_uid).execute()

        export_payload["profile"] = prof.data[0] if prof.data else {}
        export_payload["compass_scores"] = comp.data or []
        export_payload["compass_calibrations"] = cals.data or []
        export_payload["compass_state"] = cstate.data[0] if cstate.data else {}
        export_payload["conversations"] = convs.data or []
        export_payload["messages"] = msgs.data or []
        export_payload["message_feedback"] = fb.data or []
        export_payload["insights"] = ins.data or []
        export_payload["goals"] = goals.data or []
        try:
            chk_rows = supabase.table("goal_checklists").select("*").eq("user_id", auth_uid).execute()
            chk_items = supabase.table("goal_checklist_items").select("*").eq("user_id", auth_uid).execute()
            export_payload["checklists"] = [
                {
                    **(c or {}),
                    "items": [it for it in (chk_items.data or []) if it.get("checklist_id") == c.get("id")],
                }
                for c in (chk_rows.data or [])
            ]
        except Exception:
            export_payload["checklists"] = []
        export_payload["reminders"] = rems.data or []
        jrn = supabase.table("falk_compass_journal").select("*").eq("user_id", auth_uid).execute()
        fmem = supabase.table("falk_memory").select("*").eq("user_id", auth_uid).execute()

        export_payload["promo_redemptions"] = promos.data or []
        export_payload["organization_members"] = org_members.data or []
        export_payload["compass_journal"] = jrn.data or []
        export_payload["falk_memory"] = fmem.data or []
        try:
            mvecs = supabase.table("user_memory_vectors").select("id, session_id, memory_layer, content, metadata, created_at").eq("user_id", auth_uid).execute()
            export_payload["memory_vectors"] = mvecs.data or []
        except Exception:
            export_payload["memory_vectors"] = []
    except Exception as e:
        logging.error(f"GDPR-exportfel för {auth_uid}: {e}")
        return jsonify({"status": "error", "message": f"Exportfel: {e}"}), 500

    return jsonify({"status": "success", "export": export_payload}), 200


@app.route("/api/user/delete", methods=["DELETE", "POST", "OPTIONS"])
def delete_user_account():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid or not supabase:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs för radering."}), 401

    if not SUPABASE_SERVICE_ROLE_KEY:
        return jsonify({"status": "error", "message": "Servern saknar behörighet för permanent kontoradering."}), 500

    try:
        # 1. Hämta eventuell Stripe-koppling och avsluta aktiv prenumeration innan profilen raderas
        prof_rows = []
        p1 = supabase.table("user_profiles").select("id,user_id,stripe_customer_id,stripe_subscription_id").eq("id", auth_uid).execute()
        if p1.data:
            prof_rows.extend(p1.data)
        p2 = supabase.table("user_profiles").select("id,user_id,stripe_customer_id,stripe_subscription_id").eq("user_id", auth_uid).execute()
        if p2.data:
            prof_rows.extend(p2.data)

        stripe_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
        if stripe_key and prof_rows:
            import stripe as _stripe
            _stripe.api_key = stripe_key
            cancel_fn = getattr(_stripe.Subscription, "cancel", _stripe.Subscription.delete)
            seen_subs = set()
            seen_custs = set()
            for row in prof_rows:
                sub_id = (row.get("stripe_subscription_id") or "").strip()
                cust_id = (row.get("stripe_customer_id") or "").strip()
                if sub_id and sub_id not in seen_subs:
                    seen_subs.add(sub_id)
                    try:
                        cancel_fn(sub_id)
                    except Exception as sub_err:
                        if "no such subscription" not in str(sub_err).lower() and "canceled" not in str(sub_err).lower():
                            raise
                if cust_id and cust_id not in seen_custs:
                    seen_custs.add(cust_id)
                    try:
                        all_subs = _stripe.Subscription.list(customer=cust_id, status="all")
                        for s in getattr(all_subs, "data", []) or []:
                            sid = getattr(s, "id", None) or (s.get("id") if isinstance(s, dict) else None)
                            st = str(getattr(s, "status", None) or (s.get("status") if isinstance(s, dict) else "")).lower()
                            if sid and sid not in seen_subs and st not in ("canceled", "incomplete_expired"):
                                seen_subs.add(sid)
                                cancel_fn(sid)
                    except Exception as cust_err:
                        if "no such customer" not in str(cust_err).lower():
                            raise

        # 2. Radera all associerad användardata i samtliga tabeller
        for table_name in (
            "falk_compass_journal",
            "falk_memory",
            "message_feedback",
            "messages",
            "conversations",
            "user_insights",
            "user_goals",
            "user_reminders",
            "compass_calibrations",
            "compass_scores",
            "user_compass_states",
            "promo_redemptions",
        ):
            supabase.table(table_name).delete().eq("user_id", auth_uid).execute()

        try:
            supabase.table("user_memory_vectors").delete().eq("user_id", auth_uid).execute()
        except Exception as vec_del_err:
            logging.warning(f"user_memory_vectors radering hoppades över: {vec_del_err}")

        supabase.table("organization_members").delete().eq("user_id", auth_uid).execute()
        supabase.table("organization_invites").update({"created_by": None}).eq("created_by", auth_uid).execute()
        supabase.table("organization_invites").update({"redeemed_by": None}).eq("redeemed_by", auth_uid).execute()

        supabase.table("user_profiles").delete().eq("id", auth_uid).execute()
        supabase.table("user_profiles").delete().eq("user_id", auth_uid).execute()

        # 3. Radera inloggningskontot i Supabase Auth
        try:
            supabase.auth.admin.delete_user(auth_uid)
        except Exception as auth_del_err:
            if "not found" not in str(auth_del_err).lower():
                raise

        return jsonify({
            "status": "success",
            "message": "Ditt konto, eventuell prenumeration och all associerad data har raderats permanent enligt GDPR.",
        }), 200
    except Exception as e:
        logging.error(f"GDPR-raderingsfel för {auth_uid}: {e}")
        return jsonify({"status": "error", "message": f"Radering misslyckades: {e}"}), 500


# ---------------------------------------------------------------------------
# STRIPE CHECKOUT, CUSTOMER PORTAL & WEBHOOK
# ---------------------------------------------------------------------------
def _sanitize_redirect_url(candidate: Any, fallback: str) -> str:
    url = str(candidate or "").strip()
    if not url:
        return fallback
    allowed_prefixes = [
        "https://falk-frontend.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    custom_frontend = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    if custom_frontend:
        allowed_prefixes.append(custom_frontend)
    if any(url == prefix or url.startswith(prefix + "/") or url.startswith(prefix + "?") for prefix in allowed_prefixes):
        return url
    return fallback


def _verify_adult_and_terms(auth_uid: str) -> bool:
    if not supabase or not auth_uid:
        return False
    try:
        prof = (
            supabase.table("user_profiles")
            .select("is_adult_confirmed,terms_accepted_at,privacy_accepted_at")
            .eq("id", auth_uid)
            .limit(1)
            .execute()
        )
        if prof.data:
            row = prof.data[0]
            if row.get("is_adult_confirmed") and row.get("terms_accepted_at"):
                return True
    except Exception as e:
        logging.warning(f"Kunde inte läsa 18+/villkor från user_profiles för {auth_uid}: {e}")

    if SUPABASE_SERVICE_ROLE_KEY:
        try:
            from datetime import datetime, timezone
            user_resp = supabase.auth.admin.get_user_by_id(auth_uid)
            user_obj = getattr(user_resp, "user", None)
            meta = getattr(user_obj, "user_metadata", None) or {}
            adult_ok = bool(meta.get("age_verified_18_plus") or meta.get("is_adult_confirmed"))
            terms_ok = bool(meta.get("terms_accepted") or meta.get("terms_accepted_at"))
            if adult_ok and terms_ok:
                now_iso = datetime.now(timezone.utc).isoformat()
                payload = {
                    "id": auth_uid,
                    "user_id": str(auth_uid),
                    "is_adult_confirmed": True,
                    "terms_accepted_at": meta.get("terms_accepted_at") or now_iso,
                    "privacy_accepted_at": meta.get("privacy_accepted_at") or now_iso,
                }
                user_email = getattr(user_obj, "email", None)
                if user_email:
                    payload["email"] = user_email
                try:
                    supabase.table("user_profiles").upsert(payload, on_conflict="id").execute()
                except Exception as upsert_err:
                    logging.warning(f"Kunde inte synka user_profiles för {auth_uid}: {upsert_err}")
                return True
        except Exception as e:
            logging.warning(f"Kunde inte läsa user_metadata för {auth_uid}: {e}")
    return False


def _extract_stripe_id(val: Any) -> Optional[str]:
    if isinstance(val, dict):
        val = val.get("id")
    s = str(val or "").strip()
    return s or None


def _get_user_stripe_ids(uid: str) -> Tuple[Optional[str], Optional[str]]:
    if not supabase or not uid:
        return None, None
    try:
        res = supabase.table("user_profiles").select("stripe_customer_id,stripe_subscription_id").eq("id", uid).limit(1).execute()
        if not res.data:
            res = supabase.table("user_profiles").select("stripe_customer_id,stripe_subscription_id").eq("user_id", uid).limit(1).execute()
        if res.data:
            row = res.data[0]
            cust_id = (row.get("stripe_customer_id") or "").strip() or None
            sub_id = (row.get("stripe_subscription_id") or "").strip() or None
            return cust_id, sub_id
    except Exception as e:
        logging.warning(f"Kunde inte läsa Stripe-ID:n för {uid}: {e}")
    return None, None


def _resolve_uid_from_stripe(uid: Optional[str], customer_id: Optional[str], subscription_id: Optional[str]) -> Optional[str]:
    clean_uid = str(uid or "").strip()
    if clean_uid and clean_uid != "guest":
        return clean_uid
    if not supabase:
        return None
    if customer_id:
        res = supabase.table("user_profiles").select("id,user_id").eq("stripe_customer_id", customer_id).limit(1).execute()
        if res.data:
            return str(res.data[0].get("user_id") or res.data[0].get("id") or "").strip() or None
    if subscription_id:
        res = supabase.table("user_profiles").select("id,user_id").eq("stripe_subscription_id", subscription_id).limit(1).execute()
        if res.data:
            return str(res.data[0].get("user_id") or res.data[0].get("id") or "").strip() or None
    return None


def _sync_stripe_profile(
    uid: Optional[str],
    customer_id: Optional[str],
    subscription_id: Optional[str],
    is_premium: Optional[bool],
    clear_subscription: bool = False,
) -> None:
    if not supabase:
        return
    resolved_uid = _resolve_uid_from_stripe(uid, customer_id, subscription_id)
    if not resolved_uid or resolved_uid == "guest":
        logging.warning(f"Stripe-synk ignorerad: kunde inte koppla till användare (cust={customer_id}, sub={subscription_id})")
        return

    updates: Dict[str, Any] = {}
    if is_premium is not None:
        updates["is_premium"] = bool(is_premium)
    if customer_id:
        updates["stripe_customer_id"] = customer_id
    if clear_subscription:
        updates["stripe_subscription_id"] = None
    elif subscription_id:
        updates["stripe_subscription_id"] = subscription_id

    if not updates:
        return

    existing_by_id = supabase.table("user_profiles").select("id").eq("id", resolved_uid).execute()
    existing_by_uid = supabase.table("user_profiles").select("id").eq("user_id", resolved_uid).execute()

    if existing_by_id.data or existing_by_uid.data:
        if existing_by_id.data:
            supabase.table("user_profiles").update(updates).eq("id", resolved_uid).execute()
        if existing_by_uid.data:
            supabase.table("user_profiles").update(updates).eq("user_id", resolved_uid).execute()
    else:
        insert_payload: Dict[str, Any] = {"id": resolved_uid, "user_id": resolved_uid, **updates}
        supabase.table("user_profiles").insert(insert_payload).execute()


@app.route("/api/checkout", methods=["POST", "OPTIONS"])
def create_stripe_checkout():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, auth_email, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({
            "status": "error",
            "code": "AUTH_REQUIRED",
            "message": "Du måste vara inloggad och ha bekräftat 18+ innan du uppgraderar till Premium.",
        }), 401

    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs före köp av FALK Premium.",
        }), 403

    data = request.get_json(silent=True) or {}
    email = auth_email or str(data.get("email", "")).strip()
    success_url = _sanitize_redirect_url(data.get("success_url"), "https://falk-frontend.vercel.app/?upgrade=success")
    cancel_url = _sanitize_redirect_url(data.get("cancel_url"), "https://falk-frontend.vercel.app/?upgrade=cancel")

    stripe_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    price_id = os.getenv("STRIPE_PRICE_ID", "").strip()
    if not stripe_key or not price_id:
        return jsonify({"status": "error", "message": "Stripe är inte konfigurerat på servern."}), 500

    try:
        import stripe
        stripe.api_key = stripe_key
        existing_customer_id, _ = _get_user_stripe_ids(auth_uid)
        checkout_kwargs: Dict[str, Any] = {
            "mode": "subscription",
            "payment_method_types": ["card"],
            "client_reference_id": auth_uid,
            "line_items": [{"price": price_id, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata": {"user_id": auth_uid, "age_verified_18_plus": "true"},
            "subscription_data": {"metadata": {"user_id": auth_uid, "age_verified_18_plus": "true"}},
        }
        if existing_customer_id:
            checkout_kwargs["customer"] = existing_customer_id
        elif email:
            checkout_kwargs["customer_email"] = email

        session = stripe.checkout.Session.create(**checkout_kwargs)
        return jsonify({"status": "success", "checkout_url": session.url}), 200
    except Exception as e:
        logging.error(f"Stripe checkout-fel: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/billing/portal", methods=["POST", "OPTIONS"])
def create_stripe_portal():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, auth_email, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401

    stripe_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not stripe_key:
        return jsonify({"status": "error", "message": "Stripe är inte konfigurerat."}), 500

    data = request.get_json(silent=True) or {}
    return_url = _sanitize_redirect_url(data.get("return_url"), "https://falk-frontend.vercel.app/")

    try:
        import stripe
        stripe.api_key = stripe_key
        db_customer_id, _ = _get_user_stripe_ids(auth_uid)
        customer_id = db_customer_id
        if not customer_id and auth_email:
            customers = stripe.Customer.list(email=auth_email, limit=1)
            if customers and customers.data:
                customer_id = customers.data[0].id
        if not customer_id:
            try:
                subs = stripe.Subscription.search(query=f"metadata['user_id']:'{auth_uid}'", limit=1)
                if subs and subs.data:
                    customer_id = _extract_stripe_id(subs.data[0].customer)
            except Exception:
                pass
        if not customer_id:
            return jsonify({"status": "error", "message": "Ingen aktiv Stripe-kund hittades för kontot."}), 404

        if not db_customer_id:
            try:
                _sync_stripe_profile(auth_uid, customer_id, None, None)
            except Exception as sync_err:
                logging.warning(f"Kunde inte cacha stripe_customer_id vid portalöppning: {sync_err}")

        portal = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=return_url,
        )
        return jsonify({"status": "success", "portal_url": portal.url}), 200
    except Exception as e:
        logging.error(f"Stripe portal-fel: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/webhook", methods=["POST"])
def stripe_webhook():
    payload = request.data
    sig_header = request.headers.get("Stripe-Signature", "")
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    stripe_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not webhook_secret:
        logging.error("STRIPE_WEBHOOK_SECRET saknas - avvisar webhook (fail-closed).")
        return jsonify({"status": "error", "message": "Webhook-signatur ej konfigurerad."}), 500

    try:
        import stripe
        stripe.api_key = stripe_key
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except Exception as sig_err:
        logging.error(f"Stripe webhook-signaturfel: {sig_err}")
        return jsonify({"status": "error", "message": str(sig_err)}), 400

    if not event:
        return jsonify({"status": "ignored"}), 200

    try:
        event_type = event.get("type", "")
        obj = event.get("data", {}).get("object", {})

        if event_type == "checkout.session.completed":
            uid = obj.get("client_reference_id") or (obj.get("metadata") or {}).get("user_id")
            cust_id = _extract_stripe_id(obj.get("customer"))
            sub_id = _extract_stripe_id(obj.get("subscription"))
            _sync_stripe_profile(uid, cust_id, sub_id, is_premium=True)

        elif event_type in ("customer.subscription.created", "customer.subscription.updated"):
            uid = (obj.get("metadata") or {}).get("user_id")
            cust_id = _extract_stripe_id(obj.get("customer"))
            sub_id = _extract_stripe_id(obj.get("id"))
            sub_status = str(obj.get("status", "")).lower()
            if sub_status in ("active", "trialing"):
                _sync_stripe_profile(uid, cust_id, sub_id, is_premium=True)
            elif sub_status in ("canceled", "unpaid", "incomplete_expired"):
                _sync_stripe_profile(uid, cust_id, sub_id, is_premium=False, clear_subscription=True)
            else:
                _sync_stripe_profile(uid, cust_id, sub_id, is_premium=None)

        elif event_type == "customer.subscription.deleted":
            uid = (obj.get("metadata") or {}).get("user_id")
            cust_id = _extract_stripe_id(obj.get("customer"))
            sub_id = _extract_stripe_id(obj.get("id"))
            _sync_stripe_profile(uid, cust_id, sub_id, is_premium=False, clear_subscription=True)

        return jsonify({"status": "received"}), 200
    except Exception as e:
        logging.error(f"Stripe webhook-bearbetningsfel: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500



_PROMO_REDEEM_ATTEMPTS: dict[str, list[float]] = {}


@app.route("/api/billing/redeem-promo", methods=["POST", "OPTIONS"])
def redeem_promo_code_route():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({
            "status": "error",
            "code": "AUTH_REQUIRED",
            "message": "Du måste vara inloggad och ha bekräftat 18+ innan du aktiverar en rabattkod.",
        }), 401

    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs före aktivering av FALK Premium.",
        }), 403

    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    # Brute-force-skydd: max 5 försök per 10 minuter och användare
    import time as _time
    now_ts = _time.time()
    recent = [ts for ts in _PROMO_REDEEM_ATTEMPTS.get(auth_uid, []) if now_ts - ts < 600]
    if len(recent) >= 5:
        _PROMO_REDEEM_ATTEMPTS[auth_uid] = recent
        return jsonify({
            "status": "error",
            "code": "RATE_LIMITED",
            "message": "För många försök. Vänta en stund och försök igen.",
        }), 429
    recent.append(now_ts)
    _PROMO_REDEEM_ATTEMPTS[auth_uid] = recent

    data = request.get_json(silent=True) or {}
    raw_code = str(data.get("code", "")).strip()
    if not raw_code or len(raw_code) > 64:
        return jsonify({
            "status": "error",
            "code": "INVALID_CODE",
            "message": "Ange en giltig rabattkod.",
        }), 400

    try:
        rpc_res = supabase.rpc(
            "redeem_promo_code",
            {"p_user_id": auth_uid, "p_code": raw_code},
        ).execute()
        payload = rpc_res.data
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        if not isinstance(payload, dict):
            payload = {}

        if payload.get("ok") is True:
            return jsonify({
                "status": "success",
                "code": payload.get("code", "REDEEMED"),
                "message": payload.get("message", "Premium har aktiverats!"),
                "is_premium": True,
            }), 200

        err_code = str(payload.get("code") or "INVALID_CODE")
        err_msg = str(payload.get("message") or "Ogiltig eller inaktiv rabattkod.")
        http_status = 409 if err_code == "ALREADY_REDEEMED" else 400
        return jsonify({
            "status": "error",
            "code": err_code,
            "message": err_msg,
        }), http_status
    except Exception as e:
        logging.error(f"Promo-inlösenfel för {auth_uid}: {e}")
        return jsonify({
            "status": "error",
            "message": "Kunde inte verifiera rabattkoden just nu. Försök igen.",
        }), 500


# ---------------------------------------------------------------------------
# B2B MULTI-TENANCY (HR / FÖRSÄKRING — STRIKT K-ANONYMITET >= 5)
# ---------------------------------------------------------------------------
_B2B_SURVEY_ANON_STATS: Dict[str, Dict[str, Any]] = {}
_B2B_SURVEY_STATS_TABLE = (os.getenv("B2B_SURVEY_STATS_TABLE") or "b2b_survey_stats").strip()


_B2B_SURVEY_RETENTION_DAYS = max(0, int(os.getenv("B2B_SURVEY_RETENTION_DAYS") or "365"))


def _purge_expired_b2b_survey_stats() -> None:
    if not supabase or not _B2B_SURVEY_STATS_TABLE or _B2B_SURVEY_RETENTION_DAYS <= 0:
        return
    try:
        from datetime import datetime, timedelta, timezone
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_B2B_SURVEY_RETENTION_DAYS)).isoformat()
        supabase.table(_B2B_SURVEY_STATS_TABLE).delete().lt("updated_at", cutoff).execute()
    except Exception as e:
        logging.debug(f"B2B enkätgallring hoppades över (tabell saknar updated_at eller policy): {e}")


def _persist_b2b_survey_dispatch_stat(org_key: str, dispatched_count: int) -> None:
    entry = _B2B_SURVEY_ANON_STATS.setdefault(
        org_key,
        {"dispatched_count": 0, "respondent_uids": set()},
    )
    entry["dispatched_count"] = int(dispatched_count or 0)
    _purge_expired_b2b_survey_stats()
    if not supabase or not _B2B_SURVEY_STATS_TABLE:
        return
    try:
        supabase.table(_B2B_SURVEY_STATS_TABLE).upsert(
            {
                "survey_key": org_key,
                "dispatched_count": int(dispatched_count or 0),
            },
            on_conflict="survey_key",
        ).execute()
    except Exception as e:
        logging.debug(f"B2B enkätstatistik upsert hoppades över (fallback till minne): {e}")


def _record_b2b_survey_response_stat(org_key: str, respondent_uid: str):
    entry = _B2B_SURVEY_ANON_STATS.setdefault(
        org_key,
        {"dispatched_count": 0, "respondent_uids": set()},
    )
    if not isinstance(entry.get("respondent_uids"), set):
        entry["respondent_uids"] = set(entry.get("respondent_uids") or [])
    entry["respondent_uids"].add(respondent_uid)

    responded_count = len(entry["respondent_uids"])
    recipient_count = int(entry.get("dispatched_count") or 0)

    if supabase and _B2B_SURVEY_STATS_TABLE:
        try:
            existing = (
                supabase.table(_B2B_SURVEY_STATS_TABLE)
                .select("dispatched_count, respondent_count")
                .eq("survey_key", org_key)
                .limit(1)
                .execute()
            )
            rows = getattr(existing, "data", None) or []
            if rows:
                db_disp = int(rows[0].get("dispatched_count") or 0)
                db_resp = int(rows[0].get("respondent_count") or 0)
                if db_disp > recipient_count:
                    recipient_count = db_disp
                    entry["dispatched_count"] = db_disp
                new_resp = max(db_resp, responded_count)
                responded_count = new_resp
                supabase.table(_B2B_SURVEY_STATS_TABLE).update(
                    {
                        "dispatched_count": recipient_count,
                        "respondent_count": responded_count,
                    }
                ).eq("survey_key", org_key).execute()
            else:
                supabase.table(_B2B_SURVEY_STATS_TABLE).insert(
                    {
                        "survey_key": org_key,
                        "dispatched_count": recipient_count,
                        "respondent_count": responded_count,
                    }
                ).execute()
        except Exception as e:
            logging.debug(f"B2B enkätstatistik persistering hoppades över (fallback till minne): {e}")

    return responded_count, recipient_count
_B2B_JOIN_ATTEMPTS: dict[str, list[float]] = {}
_B2B_ADMIN_ROLES = ("hr_admin", "insurer_admin", "org_admin", "admin")
_B2B_VALID_ROLES = ("member", "hr_admin", "insurer_admin", "org_admin", "hr_viewer")


def _get_active_b2b_admin_membership(auth_uid: str, requested_org_id: Optional[str] = None) -> Tuple[Optional[dict], Optional[dict]]:
    if not supabase or not auth_uid:
        return None, None
    try:
        query = (
            supabase.table("organization_members")
            .select("id,org_id,user_id,role,department,status,joined_at")
            .eq("user_id", auth_uid)
            .eq("status", "active")
            .in_("role", list(_B2B_ADMIN_ROLES))
        )
        if requested_org_id:
            query = query.eq("org_id", requested_org_id)
        mem_res = query.limit(10).execute()
        memberships = mem_res.data or []
        for mem in memberships:
            oid = mem.get("org_id")
            if not oid:
                continue
            org_res = (
                supabase.table("organizations")
                .select("id,name,org_type,seat_limit,status,allowed_domains")
                .eq("id", oid)
                .eq("status", "active")
                .limit(1)
                .execute()
            )
            if org_res.data:
                return mem, org_res.data[0]
    except Exception as e:
        logging.warning(f"B2B admin-kontroll misslyckades för {auth_uid}: {e}")
    return None, None


_WAYJS_LEADERSHIP_ROLES = ("wayjs_leadership", "admin")


def _is_wayjs_leadership_user(auth_uid: str, email: Optional[str] = None) -> bool:
    if not auth_uid:
        return False

    allowed_ids = {
        item.strip()
        for item in os.getenv("WAYJS_LEADERSHIP_USER_IDS", "").split(",")
        if item.strip()
    }
    if auth_uid in allowed_ids:
        return True

    allowed_emails = {
        item.strip().lower()
        for item in os.getenv("WAYJS_LEADERSHIP_EMAILS", "").split(",")
        if item.strip()
    }
    if email and email.strip().lower() in allowed_emails:
        return True

    if not supabase:
        return False

    try:
        mem_res = (
            supabase.table("organization_members")
            .select("org_id,role,status")
            .eq("user_id", auth_uid)
            .eq("status", "active")
            .in_("role", list(_WAYJS_LEADERSHIP_ROLES))
            .limit(10)
            .execute()
        )
        for mem in mem_res.data or []:
            oid = mem.get("org_id")
            if not oid:
                continue
            org_res = (
                supabase.table("organizations")
                .select("id,name,org_type,status")
                .eq("id", oid)
                .eq("status", "active")
                .limit(1)
                .execute()
            )
            for org in org_res.data or []:
                org_type = str(org.get("org_type") or "").strip().lower()
                org_name = str(org.get("name") or "").strip().lower()
                if org_type in ("wayjs", "wayjs_leadership", "internal_leadership") or "wayjs" in org_name:
                    return True
    except Exception as e:
        logging.warning(f"Wayjs ledningskontroll misslyckades för {auth_uid}: {e}")

    return False


def _build_wayjs_action_recommendations(stats_payload: dict) -> list[dict]:
    recs: list[dict] = []
    a1 = stats_payload.get("a1_value_and_utility") or {}
    a2 = stats_payload.get("a2_flow_and_dropoff") or {}
    a3 = stats_payload.get("a3_trends_and_feedback") or {}

    active_curr = int(a1.get("active_users_period") or 0)
    active_prev = int(a1.get("active_users_prev_period") or 0)
    returning_users = int(a1.get("returning_users_period") or 0)
    goals = a1.get("goals") or {}
    insights = a1.get("insights") or {}
    calibrations = a1.get("calibrations") or {}
    feedback = a1.get("feedback") or {}

    convs = int(a2.get("conversations_period") or 0)
    short_convs = int(a2.get("short_conversations_le_2_msgs") or 0)
    single_user_turn = int(a2.get("zero_or_single_user_turn_convs") or 0)
    avg_msgs = float(a2.get("avg_messages_per_conversation") or 0.0)

    pos_fb = int(feedback.get("positive_feedback") or 0)
    neg_fb = int(feedback.get("negative_feedback") or 0)
    text_fb_count = int(feedback.get("text_feedback_period") or 0)
    recent_text_feedback = a3.get("recent_text_feedback") or []

    if convs > 0 and (short_convs / convs >= 0.45 or single_user_turn / convs >= 0.35):
        recs.append({
            "id": "dropoff_early_turns",
            "area": "A2 - Samtalsflöde & Drop-off",
            "priority": "hög",
            "title": "Minska tidigt avhopp i nya samtal",
            "observation": f"{short_convs} av {convs} samtal har högst 2 meddelanden och {single_user_turn} har högst 1 användartur.",
            "recommended_action": "Förtydliga första svarets konkreta nästa steg och ställ en fokuserad fråga som sänker tröskeln för tur 2.",
        })

    if active_curr > 0 and (returning_users / active_curr < 0.35):
        recs.append({
            "id": "retention_follow_up",
            "area": "A1 - Nytta & Återkomst",
            "priority": "hög",
            "title": "Stärk återkommande användning mellan sessioner",
            "observation": f"Endast {returning_users} av {active_curr} aktiva användare har minst 2 användarmeddelanden i perioden.",
            "recommended_action": "Avsluta fler sessioner med ett tydligt mikro-åtagande och koppla det till sparade insikter eller påminnelser.",
        })

    if active_curr > 0 and int(goals.get("goals_period") or 0) == 0 and int(insights.get("insights_period") or 0) == 0:
        recs.append({
            "id": "value_capture_goals_insights",
            "area": "A1 & A3 - Mål & Insikter",
            "priority": "medel",
            "title": "Öka omsättningen av samtal till mål och insikter",
            "observation": "Inga nya mål eller insikter skapades under vald period trots aktiv samtalsvolym.",
            "recommended_action": "Föreslå en kort insikt eller ett konkret delmål när användaren formulerat en tydlig riktning i samtalet.",
        })

    if active_curr > 0 and int(calibrations.get("calibrations_period") or 0) == 0:
        recs.append({
            "id": "compass_calibration_cadence",
            "area": "A1 - Kompass & Kalibrering",
            "priority": "medel",
            "title": "Aktivera fler kompasskalibreringar",
            "observation": "Inga kompasskalibreringar registrerades under vald period.",
            "recommended_action": "Lyft fram kompasskalibrering som en snabb check-in när användaren upplever obalans eller vill följa upp sin riktning.",
        })

    if (pos_fb + neg_fb) >= 3 and (neg_fb / (pos_fb + neg_fb)) >= 0.30:
        recs.append({
            "id": "negative_feedback_review",
            "area": "A1 & A3 - Användarfeedback",
            "priority": "hög",
            "title": "Granska mönster i negativ feedback och fritextsvar",
            "observation": f"Negativ feedback utgör {neg_fb} av {pos_fb + neg_fb} betyg ({text_fb_count} fritextsvar i perioden).",
            "recommended_action": "Gå igenom senaste fritextfeedback i ledningsvyn och justera ton, längd eller styrning där användare saknar konkret hjälp.",
        })

    if active_prev > 0 and active_curr < active_prev * 0.85:
        recs.append({
            "id": "period_activity_dip",
            "area": "A3 - Utvecklingstrend",
            "priority": "medel",
            "title": "Följ upp lägre aktivitet jämfört med föregående period",
            "observation": f"Aktiva användare gick från {active_prev} föregående period till {active_curr} aktuell period.",
            "recommended_action": "Jämför tidsseriedata mot eventuella release- eller flödesändringar och följ upp med riktade insatser.",
        })

    goals_period = int(goals.get("goals_period") or 0)
    insights_period = int(insights.get("insights_period") or 0)
    calibrations_period = int(calibrations.get("calibrations_period") or 0)

    if active_curr >= 5 and (goals_period + calibrations_period) == 0:
        recs.append({
            "id": "loop_followup_activation",
            "area": "A1 & A4 - Effektloop & Uppföljning",
            "priority": "medel",
            "title": "Förstärk övergången från insikt till aktivt mål och kalibrering",
            "observation": f"{active_curr} aktiva användare under perioden men 0 nya mål eller kalibreringar registrerade.",
            "recommended_action": "Lyft fram små nästa steg direkt kopplade till sparade insikter och uppmuntra till snabb uppföljningskalibrering.",
        })

    if not recs:
        recs.append({
            "id": "steady_baseline",
            "area": "A1–A3 - Övergripande hälsa",
            "priority": "låg",
            "title": "Bibehåll nuvarande nivå och följ upp fritextfeedback löpande",
            "observation": f"Snittlängd per samtal är {avg_msgs} meddelanden med {len(recent_text_feedback)} synliga fritextsvar.",
            "recommended_action": "Fortsätt följa dagliga trender och använd fritextfeedback för att finjustera coaching- och reflektionstöd.",
        })

    return recs


@app.route("/api/admin/wayjs-leadership", methods=["GET", "OPTIONS"])
def api_wayjs_leadership():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, auth_email, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"error": "Autentisering krävs."}), 401

    if not _is_wayjs_leadership_user(auth_uid, auth_email):
        return jsonify({"error": "Åtkomst nekad. Endast Wayjs ledning har behörighet."}), 403

    try:
        days = int(request.args.get("days", "30"))
    except ValueError:
        days = 30
    days = max(1, min(days, 365))

    if not supabase:
        return jsonify({"error": "Databaskoppling saknas."}), 500

    try:
        rpc_res = supabase.rpc("get_wayjs_leadership_stats", {"p_days": days}).execute()
        stats_payload = rpc_res.data if isinstance(rpc_res.data, dict) else {}
        if isinstance(rpc_res.data, list) and rpc_res.data and isinstance(rpc_res.data[0], dict):
            stats_payload = rpc_res.data[0]
    except Exception as e:
        logging.error(f"Fel vid hämtning av Wayjs ledningsstatistik: {e}")
        return jsonify({"error": "Kunde inte hämta ledningsstatistik."}), 500

    recommendations = _build_wayjs_action_recommendations(stats_payload)
    a3 = stats_payload.get("a3_trends_and_feedback") or {}
    raw_feedback = a3.get("recent_text_feedback") or []
    recent_text_feedback = []

    msg_ids = [
        str(item.get("message_id")).strip()
        for item in raw_feedback
        if isinstance(item, dict) and item.get("message_id")
    ]
    excerpts_by_msg_id: Dict[str, str] = {}
    opt_out_msg_ids: set[str] = set()

    if msg_ids:
        try:
            logs_res = (
                supabase.table("falk_system_logs")
                .select("details,created_at")
                .eq("event_type", "user_feedback")
                .order("created_at", desc=True)
                .limit(200)
                .execute()
            )
            for row in logs_res.data or []:
                details = row.get("details") if isinstance(row, dict) else {}
                if not isinstance(details, dict):
                    continue
                mid = str(details.get("message_id") or "").strip()
                if not mid or mid not in msg_ids:
                    continue
                if details.get("include_context") is False:
                    opt_out_msg_ids.add(mid)
                elif mid not in excerpts_by_msg_id:
                    exc = str(details.get("message_excerpt") or "").strip()
                    if exc:
                        excerpts_by_msg_id[mid] = exc
        except Exception as e:
            logging.warning(f"Kunde inte läsa feedback-kontext från falk_system_logs: {e}")

        missing_ids = [mid for mid in msg_ids if mid not in excerpts_by_msg_id and mid not in opt_out_msg_ids]
        if missing_ids:
            try:
                msgs_res = (
                    supabase.table("messages")
                    .select("id,content")
                    .in_("id", missing_ids[:50])
                    .execute()
                )
                for mrow in msgs_res.data or []:
                    if isinstance(mrow, dict) and mrow.get("id"):
                        mid = str(mrow["id"]).strip()
                        mcont = str(mrow.get("content") or "").strip()
                        if mcont and mid not in excerpts_by_msg_id:
                            excerpts_by_msg_id[mid] = mcont[:500]
            except Exception as e:
                logging.warning(f"Kunde inte slå upp meddelandetext i messages: {e}")

    k_min = 5
    a1_stats = stats_payload.get("a1_value_and_utility") or {}
    fb_stats = a1_stats.get("feedback") or {}
    cohort_size = max(
        int(a1_stats.get("active_users_period") or 0),
        int(fb_stats.get("positive_feedback") or 0) + int(fb_stats.get("negative_feedback") or 0),
        len(raw_feedback),
    )
    k_anonymity_met = cohort_size >= k_min

    recent_feedback_logs = []
    try:
        recent_logs_res = (
            supabase.table("falk_system_logs")
            .select("details,created_at")
            .eq("event_type", "user_feedback")
            .order("created_at", desc=True)
            .limit(100)
            .execute()
        )
        recent_feedback_logs = recent_logs_res.data or []
    except Exception as e_recent_logs:
        logging.warning(f"Kunde inte läsa feedbackloggar för opt-out-kontroll: {e_recent_logs}")

    for item in raw_feedback:
        if not isinstance(item, dict):
            continue
        enriched = {k: v for k, v in item.items() if k != "user_id"}
        mid = str(enriched.get("message_id") or "").strip()
        fb_txt = str(enriched.get("feedback_text") or enriched.get("comment") or "").strip()

        explicit_opt_out = (
            enriched.get("context_mode") == "excluded"
            or enriched.get("include_context") is False
            or (bool(mid) and mid in opt_out_msg_ids)
        )

        matched_excerpt = ""
        if not explicit_opt_out and k_anonymity_met:
            for lrow in recent_feedback_logs:
                if not isinstance(lrow, dict):
                    continue
                ldet = lrow.get("details") if isinstance(lrow.get("details"), dict) else {}
                lmid = str(ldet.get("message_id") or "").strip()
                ltxt = str(ldet.get("feedback_text") or "").strip()
                lexc = str(ldet.get("message_excerpt") or "").strip()

                same_msg = bool(mid and lmid and mid == lmid)
                same_text = bool(fb_txt and ltxt == fb_txt)

                if same_msg or same_text:
                    if ldet.get("include_context") is False:
                        explicit_opt_out = True
                        matched_excerpt = ""
                        break
                    if ldet.get("include_context") is True and lexc and not matched_excerpt:
                        matched_excerpt = lexc

        if explicit_opt_out:
            enriched["message_excerpt"] = ""
            enriched["context_mode"] = "excluded"
        elif not k_anonymity_met:
            enriched["message_excerpt"] = ""
            enriched["context_mode"] = "k_anonymity_suppressed"
        else:
            if not enriched.get("message_excerpt") and matched_excerpt:
                enriched["message_excerpt"] = matched_excerpt

        recent_text_feedback.append(enriched)

    return jsonify({
        "status": "success",
        "days": days,
        "stats": stats_payload,
        "recommendations": recommendations,
        "recent_text_feedback": recent_text_feedback,
        "loop_summary": {
            "active_users_period": int(a1_stats.get("active_users_period") or 0),
            "returning_users_period": int(a1_stats.get("returning_users_period") or 0),
            "goals_period": int((a1_stats.get("goals") or {}).get("goals_period") or 0),
            "insights_period": int((a1_stats.get("insights") or {}).get("insights_period") or 0),
            "calibrations_period": int((a1_stats.get("calibrations") or {}).get("calibrations_period") or 0),
        },
        "privacy": {
            "k_min": k_min,
            "cohort_size": cohort_size,
            "k_anonymity_met": k_anonymity_met,
        },
    }), 200


@app.route("/api/b2b/join", methods=["POST", "OPTIONS"])
def b2b_join_organization():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, auth_email, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({
            "status": "error",
            "code": "AUTH_REQUIRED",
            "message": "Du måste vara inloggad för att ansluta till en organisation.",
        }), 401

    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs före aktivering av organisationslicens.",
        }), 403

    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    import time as _time
    from datetime import datetime, timezone

    now_ts = _time.time()
    recent = [ts for ts in _B2B_JOIN_ATTEMPTS.get(auth_uid, []) if now_ts - ts < 600]
    if len(recent) >= 10:
        _B2B_JOIN_ATTEMPTS[auth_uid] = recent
        return jsonify({
            "status": "error",
            "code": "RATE_LIMITED",
            "message": "För många försök. Vänta en stund och försök igen.",
        }), 429
    recent.append(now_ts)
    _B2B_JOIN_ATTEMPTS[auth_uid] = recent

    data = request.get_json(silent=True) or {}
    raw_code = str(data.get("invite_code") or data.get("code") or "").strip()
    requested_org_id = str(data.get("org_id") or "").strip() or None

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    try:
        invite_row = None
        org_row = None
        target_role = "member"
        target_department = None

        if raw_code:
            if len(raw_code) > 64 or "%" in raw_code or "_" in raw_code:
                return jsonify({
                    "status": "error",
                    "code": "INVALID_INVITE_CODE",
                    "message": "Ogiltig inbjudningskod.",
                }), 400

            inv_res = (
                supabase.table("organization_invites")
                .select("id,org_id,invite_code,email,role,department,max_uses,used_count,is_active,expires_at")
                .eq("invite_code", raw_code)
                .limit(1)
                .execute()
            )
            if not inv_res.data and raw_code != raw_code.upper():
                inv_res = (
                    supabase.table("organization_invites")
                    .select("id,org_id,invite_code,email,role,department,max_uses,used_count,is_active,expires_at")
                    .eq("invite_code", raw_code.upper())
                    .limit(1)
                    .execute()
                )
            if not inv_res.data:
                return jsonify({
                    "status": "error",
                    "code": "INVALID_INVITE_CODE",
                    "message": "Inbjudningskoden hittades inte.",
                }), 404

            invite_row = inv_res.data[0]
            if not invite_row.get("is_active"):
                return jsonify({
                    "status": "error",
                    "code": "INVITE_INACTIVE",
                    "message": "Inbjudningskoden är inte längre aktiv.",
                }), 400

            expires_at_raw = invite_row.get("expires_at")
            if expires_at_raw:
                exp_dt = datetime.fromisoformat(str(expires_at_raw).replace("Z", "+00:00"))
                if exp_dt <= now_dt:
                    return jsonify({
                        "status": "error",
                        "code": "INVITE_EXPIRED",
                        "message": "Inbjudningskoden har gått ut.",
                    }), 400

            max_uses = int(invite_row.get("max_uses") or 0)
            used_count = int(invite_row.get("used_count") or 0)
            if max_uses > 0 and used_count >= max_uses:
                return jsonify({
                    "status": "error",
                    "code": "INVITE_EXHAUSTED",
                    "message": "Inbjudningskoden har redan förbrukats.",
                }), 409

            locked_email = (invite_row.get("email") or "").strip().lower()
            if locked_email and (not auth_email or auth_email.strip().lower() != locked_email):
                return jsonify({
                    "status": "error",
                    "code": "INVITE_EMAIL_MISMATCH",
                    "message": "Den här inbjudningskoden är knuten till en annan e-postadress.",
                }), 403

            org_res = (
                supabase.table("organizations")
                .select("id,name,org_type,seat_limit,status,allowed_domains")
                .eq("id", invite_row["org_id"])
                .limit(1)
                .execute()
            )
            if not org_res.data or org_res.data[0].get("status") != "active":
                return jsonify({
                    "status": "error",
                    "code": "ORG_INACTIVE",
                    "message": "Organisationen är inte aktiv.",
                }), 403

            org_row = org_res.data[0]
            candidate_role = str(invite_row.get("role") or "member").strip()
            target_role = candidate_role if candidate_role in _B2B_VALID_ROLES else "member"
            target_department = (invite_row.get("department") or "").strip() or None

        else:
            if not auth_email or "@" not in auth_email:
                return jsonify({
                    "status": "error",
                    "code": "INVITE_CODE_REQUIRED",
                    "message": "Ange en inbjudningskod från din arbetsgivare eller försäkringsgivare.",
                }), 400

            email_domain = auth_email.split("@", 1)[1].strip().lower()
            dom_query = (
                supabase.table("organizations")
                .select("id,name,org_type,seat_limit,status,allowed_domains")
                .eq("status", "active")
                .contains("allowed_domains", [email_domain])
            )
            if requested_org_id:
                dom_query = dom_query.eq("id", requested_org_id)
            dom_res = dom_query.limit(1).execute()
            if not dom_res.data:
                return jsonify({
                    "status": "error",
                    "code": "DOMAIN_NOT_ENROLLED",
                    "message": "Din e-postdomän är inte kopplad till någon aktiv organisation. Ange en giltig inbjudningskod.",
                }), 404

            org_row = dom_res.data[0]
            target_role = "member"
            target_department = str(data.get("department") or "").strip() or None

        org_id = org_row["id"]

        existing_res = (
            supabase.table("organization_members")
            .select("id,role,department,status,joined_at")
            .eq("org_id", org_id)
            .eq("user_id", auth_uid)
            .limit(1)
            .execute()
        )
        existing_member = existing_res.data[0] if existing_res.data else None

        if existing_member and existing_member.get("status") == "active":
            role_rank = {
                "member": 1,
                "hr_viewer": 2,
                "hr_admin": 3,
                "insurer_admin": 3,
                "org_admin": 4,
                "admin": 5,
            }
            current_role = existing_member.get("role") or "member"
            effective_role = current_role
            effective_department = existing_member.get("department")
            role_upgraded = False

            if invite_code and role_rank.get(target_role, 0) > role_rank.get(current_role, 0):
                upd_payload = {"role": target_role}
                if target_department:
                    upd_payload["department"] = target_department
                supabase.table("organization_members").update(upd_payload).eq("id", existing_member["id"]).execute()
                effective_role = target_role
                if target_department:
                    effective_department = target_department
                role_upgraded = True

            return jsonify({
                "status": "success",
                "already_member": not role_upgraded,
                "role_upgraded": role_upgraded,
                "is_premium": True,
                "organization": {
                    "id": org_id,
                    "name": org_row.get("name"),
                    "org_type": org_row.get("org_type"),
                },
                "membership": {
                    "id": existing_member.get("id"),
                    "role": effective_role,
                    "department": effective_department,
                    "status": "active",
                },
            }), 200

        active_seats_res = (
            supabase.table("organization_members")
            .select("id", count="exact")
            .eq("org_id", org_id)
            .eq("status", "active")
            .execute()
        )
        active_seats = active_seats_res.count if active_seats_res.count is not None else len(active_seats_res.data or [])
        seat_limit = int(org_row.get("seat_limit") or 0)
        if seat_limit > 0 and active_seats >= seat_limit:
            return jsonify({
                "status": "error",
                "code": "SEAT_LIMIT_REACHED",
                "message": "Organisationens licenstak är uppnått. Kontakta er administratör.",
            }), 409

        if existing_member:
            upd_res = (
                supabase.table("organization_members")
                .update({
                    "role": target_role,
                    "department": target_department,
                    "status": "active",
                    "joined_at": now_iso,
                    "revoked_at": None,
                })
                .eq("id", existing_member["id"])
                .execute()
            )
            member_row = (upd_res.data or [existing_member])[0]
        else:
            ins_res = (
                supabase.table("organization_members")
                .insert({
                    "org_id": org_id,
                    "user_id": auth_uid,
                    "role": target_role,
                    "department": target_department,
                    "status": "active",
                    "joined_at": now_iso,
                })
                .execute()
            )
            member_row = (ins_res.data or [{}])[0]

        if invite_row:
            new_used = int(invite_row.get("used_count") or 0) + 1
            max_u = int(invite_row.get("max_uses") or 0)
            still_active = False if (max_u > 0 and new_used >= max_u) else True
            supabase.table("organization_invites").update({
                "used_count": new_used,
                "redeemed_by": auth_uid,
                "redeemed_at": now_iso,
                "is_active": still_active,
            }).eq("id", invite_row["id"]).execute()

        return jsonify({
            "status": "success",
            "already_member": False,
            "is_premium": True,
            "message": f"Välkommen! Ditt organisationssäte hos {org_row.get('name')} är nu aktivt.",
            "organization": {
                "id": org_id,
                "name": org_row.get("name"),
                "org_type": org_row.get("org_type"),
            },
            "membership": {
                "id": member_row.get("id"),
                "role": member_row.get("role", target_role),
                "department": member_row.get("department", target_department),
                "status": "active",
            },
        }), 200
    except Exception as e:
        logging.error(f"B2B join-fel för {auth_uid}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte aktivera organisationssätet just nu."}), 500


@app.route("/api/b2b/org/analytics", methods=["GET", "OPTIONS"])
def b2b_org_analytics():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401

    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403

    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    requested_org_id = request.args.get("org_id", "").strip() or None
    department = request.args.get("department", "").strip() or None
    period = (request.args.get("period", "all") or "all").strip().lower()
    keyword = (request.args.get("keyword", "") or "").strip().lower()
    survey_track = (request.args.get("survey_track", "all") or "all").strip().lower()

    admin_mem, org_row = _get_active_b2b_admin_membership(auth_uid, requested_org_id)
    if not admin_mem or not org_row:
        return jsonify({
            "status": "error",
            "code": "ORG_ADMIN_REQUIRED",
            "message": "Behörighet som HR- eller organisationsadministratör krävs.",
        }), 403

    org_id = org_row["id"]
    _purge_expired_b2b_survey_stats()
    try:
        rpc_res = supabase.rpc(
            "get_b2b_org_analytics",
            {"p_org_id": org_id, "p_department": department},
        ).execute()
        payload = rpc_res.data
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        if not isinstance(payload, dict):
            payload = {}

        org_prefix = f"{org_id}:"
        matched_surveys = []
        total_dispatched = 0
        total_responded = 0
        for s_key, s_entry in _B2B_SURVEY_ANON_STATS.items():
            if not str(s_key).startswith(org_prefix):
                continue
            s_title = str(s_key)[len(org_prefix):]
            lower_title = s_title.lower()
            if survey_track == "safety" and ("arbetsmilj" in lower_title or "work_env" in lower_title):
                continue
            if survey_track in ("work_env", "work_environment") and "arbetsmilj" not in lower_title and "work_env" not in lower_title:
                continue
            if keyword and keyword not in lower_title:
                continue
            disp = int(s_entry.get("dispatched_count") or 0)
            uids = s_entry.get("respondent_uids")
            resp = len(uids) if isinstance(uids, (set, list, tuple)) else int(s_entry.get("respondent_count") or 0)
            total_dispatched += disp
            total_responded += resp
            matched_surveys.append({
                "title": s_title,
                "dispatched_count": disp,
                "respondent_count": resp,
                "response_rate_pct": round((resp / disp) * 100) if disp > 0 else 0,
            })

        return jsonify({
            "status": "success",
            "organization": {
                "id": org_id,
                "name": org_row.get("name"),
                "org_type": org_row.get("org_type"),
                "seat_limit": org_row.get("seat_limit"),
            },
            "department": department,
            "filters": {
                "period": period,
                "keyword": keyword,
                "survey_track": survey_track,
            },
            "governance": {
                "min_cohort_size": 5,
                "retention_days": _B2B_SURVEY_RETENTION_DAYS,
                "admin_role": admin_mem.get("role"),
                "raw_individual_responses_exposed": False,
                "gdpr_erasure_and_export_supported": True,
            },
            "survey_overview": {
                "dispatched_count": total_dispatched,
                "respondent_count": total_responded,
                "surveys": matched_surveys,
            },
            "analytics": payload,
        }), 200
    except Exception as e:
        logging.error(f"B2B analytics-fel för org {org_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte hämta anonymiserad organisationsanalys."}), 500

@app.route("/api/b2b/org/pulse-dispatch", methods=["POST", "OPTIONS"])
def b2b_org_pulse_dispatch():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403
    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    data = request.get_json(silent=True) or {}
    requested_org_id = str(data.get("org_id") or request.args.get("org_id") or "").strip() or None
    admin_mem, org_row = _get_active_b2b_admin_membership(auth_uid, requested_org_id)
    if not admin_mem or not org_row:
        return jsonify({
            "status": "error",
            "code": "ORG_ADMIN_REQUIRED",
            "message": "Endast aktiv organisationsadministratör kan skicka ut pulsmätningar.",
        }), 403

    org_id = org_row.get("id")
    title = " ".join(str(data.get("title") or "Team-pulsmätning").split()).strip()[:120]
    questions = data.get("questions")
    clean_questions: List[str] = []
    if isinstance(questions, list):
        for q in questions[:8]:
            cq = " ".join(str(q or "").split()).strip()[:220]
            if cq:
                clean_questions.append(cq)
    if not clean_questions:
        clean_questions = [
            "Hur upplever du tydligheten i riktning och prioriteringar just nu?",
            "Hur känns balansen mellan tempo och återhämtning denna vecka?",
        ]

    raw_due = str(data.get("remind_at") or "").strip() or None
    frequency = str(data.get("frequency") or "once").strip() or "once"
    target_member_ids = data.get("member_ids")
    target_set = set(str(x).strip() for x in target_member_ids if str(x).strip()) if isinstance(target_member_ids, list) else None

    try:
        mem_res = (
            supabase.table("organization_members")
            .select("user_id, status")
            .eq("org_id", org_id)
            .eq("status", "active")
            .execute()
        )
        active_rows = mem_res.data or []
        recipient_uids: List[str] = []
        seen_uids = set()
        for r in active_rows:
            uid = str(r.get("user_id") or "").strip()
            if not uid or uid in seen_uids:
                continue
            if target_set is not None and uid not in target_set:
                continue
            seen_uids.add(uid)
            recipient_uids.append(uid)

        q_preview = " | ".join(clean_questions[:3])
        reminder_text = f"[Pulsmätning: {title}] {q_preview}"[:450]
        dispatched_count = 0
        for r_uid in recipient_uids:
            payload: Dict[str, Any] = {
                "user_id": r_uid,
                "content": reminder_text,
                "frequency": frequency,
            }
            if raw_due:
                payload["remind_at"] = raw_due
                payload["reminder_at"] = raw_due
            try:
                supabase.table("user_reminders").insert(payload).execute()
            except Exception:
                supabase.table("user_reminders").insert({
                    "user_id": r_uid,
                    "content": reminder_text,
                    "frequency": frequency,
                }).execute()
            dispatched_count += 1

        return jsonify({
            "status": "success",
            "dispatched_count": dispatched_count,
            "pulse": {
                "title": title,
                "questions": clean_questions,
                "org_id": org_id,
            },
        }), 201
    except Exception as e:
        logging.error(f"Fel vid pulsmätarutskick för org {org_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte skicka ut pulsmätningen."}), 500



@app.route("/api/b2b/org/safety-survey-dispatch", methods=["POST", "OPTIONS"])
def b2b_org_safety_survey_dispatch():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403
    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    data = request.get_json(silent=True) or {}
    requested_org_id = str(data.get("org_id") or request.args.get("org_id") or "").strip() or None
    admin_mem, org_row = _get_active_b2b_admin_membership(auth_uid, requested_org_id)
    if not admin_mem or not org_row:
        return jsonify({
            "status": "error",
            "code": "ORG_ADMIN_REQUIRED",
            "message": "Endast aktiv organisationsadministratör kan skicka ut pulsmätningar.",
        }), 403

    org_id = org_row.get("id")
    title = " ".join(str(data.get("title") or "Trygghetsenkät").split()).strip()[:120]
    questions = data.get("questions")
    clean_questions: List[str] = []
    if isinstance(questions, list):
        for q in questions[:8]:
            cq = " ".join(str(q or "").split()).strip()[:220]
            if cq:
                clean_questions.append(cq)
    if not clean_questions:
        clean_questions = [
            "Hur tryggt känns det att ta upp misstag, tveksamheter eller avvikande åsikter i teamet?",
            "Hur upplever du öppenhet, respekt och stöd när arbetsbelastningen ökar?",
        ]

    raw_due = str(data.get("deadline_at") or data.get("due_at") or data.get("remind_at") or "").strip() or None
    frequency = str(data.get("frequency") or "once").strip() or "once"
    target_member_ids = data.get("member_ids")
    target_set = set(str(x).strip() for x in target_member_ids if str(x).strip()) if isinstance(target_member_ids, list) else None

    try:
        mem_res = (
            supabase.table("organization_members")
            .select("user_id, status")
            .eq("org_id", org_id)
            .eq("status", "active")
            .execute()
        )
        active_rows = mem_res.data or []
        recipient_uids: List[str] = []
        seen_uids = set()
        for r in active_rows:
            uid = str(r.get("user_id") or "").strip()
            if not uid or uid in seen_uids:
                continue
            if target_set is not None and uid not in target_set:
                continue
            seen_uids.add(uid)
            recipient_uids.append(uid)

        q_preview = " | ".join(clean_questions[:5])
        deadline_tag = f" {{{{deadline:{raw_due[:64]}}}}}" if raw_due else ""
        reminder_text = f"[Trygghetsenkät: {title}] {q_preview}{deadline_tag}"[:450]
        dispatched_count = 0
        for r_uid in recipient_uids:
            payload: Dict[str, Any] = {
                "user_id": r_uid,
                "content": reminder_text,
                "frequency": frequency,
            }
            if raw_due:
                payload["remind_at"] = raw_due
                payload["reminder_at"] = raw_due
            try:
                supabase.table("user_reminders").insert(payload).execute()
            except Exception:
                supabase.table("user_reminders").insert({
                    "user_id": r_uid,
                    "content": reminder_text,
                    "frequency": frequency,
                }).execute()
            dispatched_count += 1

        _persist_b2b_survey_dispatch_stat(f"{org_id}:{title}", dispatched_count)
        return jsonify({
            "status": "success",
            "dispatched_count": dispatched_count,
            "recipient_count": dispatched_count,
            "response_count": 0,
            "deadline_at": raw_due,
            "safety_survey": {
                "title": title,
                "questions": clean_questions,
                "org_id": org_id,
                "deadline_at": raw_due,
            },
        }), 201
    except Exception as e:
        logging.error(f"Fel vid trygghetsenkätsutskick för org {org_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte skicka ut trygghetsenkäten."}), 500


@app.route("/api/b2b/survey-response", methods=["POST", "OPTIONS"])
def b2b_survey_response():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403

    data = request.get_json(silent=True) or {}
    reminder_id = str(data.get("reminder_id") or "").strip()[:120] or None
    survey_title = " ".join(str(data.get("survey_title") or "Enkät").split()).strip()[:140]
    survey_type = " ".join(str(data.get("survey_type") or "Enkät").split()).strip()[:80]
    raw_answers = data.get("answers")
    clean_answers: List[str] = []
    if isinstance(raw_answers, list):
        for ans in raw_answers[:12]:
            ca = " ".join(str(ans or "").split()).strip()[:1000]
            if ca:
                clean_answers.append(ca)

    if not clean_answers:
        return jsonify({
            "status": "error",
            "message": "Fyll i minst ett svar innan du skickar in enkäten.",
        }), 400

    try:
        resolved_org_id = "unscoped"
        if supabase:
            try:
                mem_res = (
                    supabase.table("organization_members")
                    .select("org_id")
                    .eq("user_id", auth_uid)
                    .eq("status", "active")
                    .limit(1)
                    .execute()
                )
                rows = getattr(mem_res, "data", None) or []
                if rows and rows[0].get("org_id"):
                    resolved_org_id = str(rows[0]["org_id"]).strip()
            except Exception as org_err:
                logging.warning(f"Kunde inte slå upp aktiv org_id för {auth_uid}: {org_err}")

        exact_org_key = f"{resolved_org_id}:{survey_title}"
        anon_responded_count, anon_recipient_count = _record_b2b_survey_response_stat(
            exact_org_key, auth_uid
        )

        if supabase and reminder_id:
            try:
                supabase.table("user_reminders").update({"is_active": False}).eq("id", reminder_id).eq("user_id", auth_uid).execute()
            except Exception as rem_err:
                logging.warning(f"Kunde inte uppdatera påminnelse {reminder_id} för {auth_uid}: {rem_err}")

        return jsonify({
            "status": "success",
            "message": "Dina enkätsvar har tagits emot.",
            "survey": {
                "title": survey_title,
                "type": survey_type,
                "answered_count": len(clean_answers),
                "anonymous_respondents_count": anon_responded_count,
                "anonymous_recipients_count": anon_recipient_count,
            },
        }), 200
    except Exception as e:
        logging.error(f"Fel vid mottagning av enkätsvar för {auth_uid}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte spara enkätsvaren."}), 500




@app.route("/api/b2b/org/one-on-one-dispatch", methods=["POST", "OPTIONS"])
def b2b_org_one_on_one_dispatch():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403
    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    data = request.get_json(silent=True) or {}
    requested_org_id = str(data.get("org_id") or request.args.get("org_id") or "").strip() or None
    admin_mem, org_row = _get_active_b2b_admin_membership(auth_uid, requested_org_id)
    if not admin_mem or not org_row:
        return jsonify({
            "status": "error",
            "code": "ORG_ADMIN_REQUIRED",
            "message": "Endast aktiv organisationsadministratör kan skicka ut pulsmätningar.",
        }), 403

    org_id = org_row.get("id")
    title = " ".join(str(data.get("title") or "Medarbetarsamtal").split()).strip()[:120]
    questions = data.get("questions")
    clean_questions: List[str] = []
    if isinstance(questions, list):
        for q in questions[:8]:
            cq = " ".join(str(q or "").split()).strip()[:220]
            if cq:
                clean_questions.append(cq)
    if not clean_questions:
        clean_questions = [
            "Vad har gett dig mest energi och tydligast riktning i rollen på sistone?",
            "Vad behöver du mest av i stöd, mandat eller prioriteringar framåt?",
        ]

    raw_due = str(data.get("remind_at") or "").strip() or None
    frequency = str(data.get("frequency") or "once").strip() or "once"
    target_member_ids = data.get("member_ids")
    target_set = set(str(x).strip() for x in target_member_ids if str(x).strip()) if isinstance(target_member_ids, list) else None

    try:
        mem_res = (
            supabase.table("organization_members")
            .select("user_id, status")
            .eq("org_id", org_id)
            .eq("status", "active")
            .execute()
        )
        active_rows = mem_res.data or []
        recipient_uids: List[str] = []
        seen_uids = set()
        for r in active_rows:
            uid = str(r.get("user_id") or "").strip()
            if not uid or uid in seen_uids:
                continue
            if target_set is not None and uid not in target_set:
                continue
            seen_uids.add(uid)
            recipient_uids.append(uid)

        q_preview = " | ".join(clean_questions[:3])
        reminder_text = f"[Medarbetarsamtal: {title}] {q_preview}"[:450]
        dispatched_count = 0
        for r_uid in recipient_uids:
            payload: Dict[str, Any] = {
                "user_id": r_uid,
                "content": reminder_text,
                "frequency": frequency,
            }
            if raw_due:
                payload["remind_at"] = raw_due
                payload["reminder_at"] = raw_due
            try:
                supabase.table("user_reminders").insert(payload).execute()
            except Exception:
                supabase.table("user_reminders").insert({
                    "user_id": r_uid,
                    "content": reminder_text,
                    "frequency": frequency,
                }).execute()
            dispatched_count += 1

        return jsonify({
            "status": "success",
            "dispatched_count": dispatched_count,
            "one_on_one": {
                "title": title,
                "questions": clean_questions,
                "org_id": org_id,
            },
        }), 201
    except Exception as e:
        logging.error(f"Fel vid medarbetarsamtalsutskick för org {org_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte skicka ut underlaget för medarbetarsamtalet."}), 500



@app.route("/api/b2b/org/followup-dispatch", methods=["POST", "OPTIONS"])
def b2b_org_followup_dispatch():
    if request.method == "OPTIONS":
        return "", 200
    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401
    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403
    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    data = request.get_json(silent=True) or {}
    requested_org_id = str(data.get("org_id") or request.args.get("org_id") or "").strip() or None
    admin_mem, org_row = _get_active_b2b_admin_membership(auth_uid, requested_org_id)
    if not admin_mem or not org_row:
        return jsonify({
            "status": "error",
            "code": "ORG_ADMIN_REQUIRED",
            "message": "Endast aktiv organisationsadministratör kan skicka ut pulsmätningar.",
        }), 403

    org_id = org_row.get("id")
    title = " ".join(str(data.get("title") or "Uppföljning & handlingspunkt").split()).strip()[:120]
    questions = data.get("questions")
    clean_questions: List[str] = []
    if isinstance(questions, list):
        for q in questions[:8]:
            cq = " ".join(str(q or "").split()).strip()[:220]
            if cq:
                clean_questions.append(cq)
    if not clean_questions:
        clean_questions = [
            "Vad har gett dig mest energi och tydligast riktning i rollen på sistone?",
            "Vad behöver du mest av i stöd, mandat eller prioriteringar framåt?",
        ]

    raw_due = str(data.get("remind_at") or "").strip() or None
    frequency = str(data.get("frequency") or "once").strip() or "once"
    target_member_ids = data.get("member_ids")
    target_set = set(str(x).strip() for x in target_member_ids if str(x).strip()) if isinstance(target_member_ids, list) else None

    try:
        mem_res = (
            supabase.table("organization_members")
            .select("user_id, status")
            .eq("org_id", org_id)
            .eq("status", "active")
            .execute()
        )
        active_rows = mem_res.data or []
        recipient_uids: List[str] = []
        seen_uids = set()
        for r in active_rows:
            uid = str(r.get("user_id") or "").strip()
            if not uid or uid in seen_uids:
                continue
            if target_set is not None and uid not in target_set:
                continue
            seen_uids.add(uid)
            recipient_uids.append(uid)

        q_preview = " | ".join(clean_questions[:3])
        reminder_text = f"[Uppföljning: {title}] {q_preview}"[:450]
        dispatched_count = 0
        for r_uid in recipient_uids:
            payload: Dict[str, Any] = {
                "user_id": r_uid,
                "content": reminder_text,
                "frequency": frequency,
            }
            if raw_due:
                payload["remind_at"] = raw_due
                payload["reminder_at"] = raw_due
            try:
                supabase.table("user_reminders").insert(payload).execute()
            except Exception:
                supabase.table("user_reminders").insert({
                    "user_id": r_uid,
                    "content": reminder_text,
                    "frequency": frequency,
                }).execute()
            dispatched_count += 1

        return jsonify({
            "status": "success",
            "dispatched_count": dispatched_count,
            "followup": {
                "title": title,
                "questions": clean_questions,
                "org_id": org_id,
            },
        }), 201
    except Exception as e:
        logging.error(f"Fel vid uppföljningsutskick för org {org_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte skicka ut uppföljningspåminnelsen."}), 500



@app.route("/api/b2b/org/members", methods=["GET", "POST", "DELETE", "OPTIONS"])
def b2b_org_members():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _, _ = _resolve_auth_user()
    if not auth_uid:
        return jsonify({"status": "error", "code": "AUTH_REQUIRED", "message": "Inloggning krävs."}), 401

    if not _verify_adult_and_terms(auth_uid):
        return jsonify({
            "status": "error",
            "code": "AGE_AND_TERMS_REQUIRED",
            "message": "Bekräftelse av 18+ och godkända villkor krävs.",
        }), 403

    if not supabase:
        return jsonify({"status": "error", "message": "Databasanslutning saknas."}), 500

    data = request.get_json(silent=True) or {}
    requested_org_id = (
        request.args.get("org_id", "").strip()
        or str(data.get("org_id") or "").strip()
        or None
    )

    admin_mem, org_row = _get_active_b2b_admin_membership(auth_uid, requested_org_id)
    if not admin_mem or not org_row:
        return jsonify({
            "status": "error",
            "code": "ORG_ADMIN_REQUIRED",
            "message": "Behörighet som HR- eller organisationsadministratör krävs.",
        }), 403

    org_id = org_row["id"]
    seat_limit = int(org_row.get("seat_limit") or 0)

    try:
        if request.method == "GET":
            members_res = (
                supabase.table("organization_members")
                .select("id,user_id,role,department,status,joined_at,revoked_at")
                .eq("org_id", org_id)
                .order("joined_at", desc=True)
                .execute()
            )
            raw_members = members_res.data or []
            active_count = sum(1 for m in raw_members if m.get("status") == "active")

            sanitized_members = []
            for m in raw_members:
                uid_m = m.get("user_id")
                member_email = None
                if SUPABASE_SERVICE_ROLE_KEY and uid_m:
                    try:
                        u_resp = supabase.auth.admin.get_user_by_id(uid_m)
                        u_obj = getattr(u_resp, "user", None)
                        member_email = getattr(u_obj, "email", None)
                    except Exception:
                        member_email = None
                sanitized_members.append({
                    "id": m.get("id"),
                    "user_id": uid_m,
                    "email": member_email,
                    "role": m.get("role"),
                    "department": m.get("department"),
                    "status": m.get("status"),
                    "joined_at": m.get("joined_at"),
                    "revoked_at": m.get("revoked_at"),
                })

            invites_res = (
                supabase.table("organization_invites")
                .select("id,invite_code,email,role,department,max_uses,used_count,is_active,expires_at,created_at")
                .eq("org_id", org_id)
                .order("created_at", desc=True)
                .limit(50)
                .execute()
            )

            return jsonify({
                "status": "success",
                "organization": {
                    "id": org_id,
                    "name": org_row.get("name"),
                    "org_type": org_row.get("org_type"),
                    "seat_limit": seat_limit,
                    "active_seats": active_count,
                    "available_seats": max(0, seat_limit - active_count) if seat_limit > 0 else None,
                },
                "members": sanitized_members,
                "invites": invites_res.data or [],
            }), 200

        caller_role = str(admin_mem.get("role") or "").strip()
        is_caller_org_admin = caller_role in ("org_admin", "admin")

        if request.method == "POST":
            action = str(data.get("action") or "create_invite").strip().lower()

            if action == "update_member":
                member_id = str(data.get("member_id") or "").strip()
                if not member_id:
                    return jsonify({"status": "error", "message": "member_id krävs."}), 400
                updates = {}
                if "department" in data:
                    updates["department"] = str(data.get("department") or "").strip() or None
                if "role" in data:
                    new_role = str(data.get("role") or "").strip()
                    if new_role not in _B2B_VALID_ROLES:
                        return jsonify({"status": "error", "message": "Ogiltig organisationsroll."}), 400
                    updates["role"] = new_role
                if not updates:
                    return jsonify({"status": "error", "message": "Inga fält att uppdatera."}), 400

                target_res = (
                    supabase.table("organization_members")
                    .select("id,user_id,role,department,status")
                    .eq("id", member_id)
                    .eq("org_id", org_id)
                    .limit(1)
                    .execute()
                )
                target_mem = (target_res.data or [None])[0]
                if not target_mem:
                    return jsonify({"status": "error", "message": "Medlemmen hittades inte i organisationen."}), 404

                target_role = str(target_mem.get("role") or "").strip()
                if "role" in updates and (
                    target_mem.get("id") == admin_mem.get("id")
                    or target_mem.get("user_id") == auth_uid
                ):
                    return jsonify({
                        "status": "error",
                        "code": "CANNOT_CHANGE_OWN_ROLE",
                        "message": "Du kan inte ändra din egen organisationsroll.",
                    }), 403

                if target_role in ("org_admin", "admin") and not is_caller_org_admin:
                    return jsonify({
                        "status": "error",
                        "code": "HIERARCHY_VIOLATION",
                        "message": "Endast org_admin kan ändra en organisationsadministratör.",
                    }), 403

                if updates.get("role") in ("org_admin", "admin") and not is_caller_org_admin:
                    return jsonify({
                        "status": "error",
                        "code": "HIERARCHY_VIOLATION",
                        "message": "Endast org_admin kan tilldela rollen org_admin.",
                    }), 403

                upd_res = (
                    supabase.table("organization_members")
                    .update(updates)
                    .eq("id", member_id)
                    .eq("org_id", org_id)
                    .execute()
                )
                return jsonify({
                    "status": "success",
                    "member": (upd_res.data or [{}])[0],
                }), 200

            import secrets
            from datetime import datetime, timedelta, timezone

            role = str(data.get("role") or "member").strip()
            if role not in _B2B_VALID_ROLES:
                return jsonify({"status": "error", "message": "Ogiltig roll för inbjudan."}), 400
            if role in ("org_admin", "admin") and not is_caller_org_admin:
                return jsonify({
                    "status": "error",
                    "code": "HIERARCHY_VIOLATION",
                    "message": "Endast org_admin kan skapa inbjudan med rollen org_admin.",
                }), 403

            max_uses = int(data.get("max_uses") or 1)
            if max_uses < 1 or max_uses > 500:
                return jsonify({"status": "error", "message": "max_uses måste vara mellan 1 och 500."}), 400

            department = str(data.get("department") or "").strip() or None
            target_email = str(data.get("email") or "").strip().lower() or None
            expires_days = int(data.get("expires_in_days") or 30)
            expires_at = (datetime.now(timezone.utc) + timedelta(days=max(1, min(365, expires_days)))).isoformat()
            invite_code = f"FALK-{secrets.token_hex(4).upper()}"

            inv_insert = (
                supabase.table("organization_invites")
                .insert({
                    "org_id": org_id,
                    "invite_code": invite_code,
                    "email": target_email,
                    "role": role,
                    "department": department,
                    "max_uses": max_uses,
                    "used_count": 0,
                    "is_active": True,
                    "expires_at": expires_at,
                    "created_by": auth_uid,
                })
                .execute()
            )
            return jsonify({
                "status": "success",
                "invite": (inv_insert.data or [{}])[0],
            }), 201

        # DELETE: Återkalla säte
        from datetime import datetime, timezone

        target_member_id = request.args.get("member_id", "").strip() or str(data.get("member_id") or "").strip()
        target_user_id = request.args.get("user_id", "").strip() or str(data.get("user_id") or "").strip()
        if not target_member_id and not target_user_id:
            return jsonify({"status": "error", "message": "member_id eller user_id krävs för återkallande."}), 400

        lookup_query = (
            supabase.table("organization_members")
            .select("id,user_id,role,status")
            .eq("org_id", org_id)
        )
        if target_member_id:
            lookup_query = lookup_query.eq("id", target_member_id)
        else:
            lookup_query = lookup_query.eq("user_id", target_user_id)

        lookup_res = lookup_query.limit(1).execute()
        target_mem = (lookup_res.data or [None])[0]
        if not target_mem:
            return jsonify({"status": "error", "message": "Medlemmen hittades inte i organisationen."}), 404

        if target_mem.get("user_id") == auth_uid or target_mem.get("id") == admin_mem.get("id"):
            return jsonify({
                "status": "error",
                "code": "CANNOT_REVOKE_SELF",
                "message": "Du kan inte återkalla din egen administratörsbehörighet.",
            }), 400

        if str(target_mem.get("role") or "").strip() in ("org_admin", "admin") and not is_caller_org_admin:
            return jsonify({
                "status": "error",
                "code": "HIERARCHY_VIOLATION",
                "message": "Endast org_admin kan återkalla en organisationsadministratör.",
            }), 403

        now_iso = datetime.now(timezone.utc).isoformat()
        rev_res = (
            supabase.table("organization_members")
            .update({"status": "revoked", "revoked_at": now_iso})
            .eq("org_id", org_id)
            .eq("id", target_mem["id"])
            .execute()
        )
        if not rev_res.data:
            return jsonify({"status": "error", "message": "Medlemmen hittades inte i organisationen."}), 404

        return jsonify({
            "status": "success",
            "message": "Organisationssätet har återkallats.",
            "member": rev_res.data[0],
        }), 200
    except Exception as e:
        logging.error(f"B2B members-fel för org {org_id}: {e}")
        return jsonify({"status": "error", "message": "Kunde inte hantera organisationsmedlemmar."}), 500



# === FALK_STEP4_PUSH_AND_PROFILE_PATCH ===
try:
    import fcntl as _falk_fcntl
except Exception:
    _falk_fcntl = None

try:
    from pywebpush import webpush as _pywebpush_send, WebPushException as _WebPushException
except Exception:
    _pywebpush_send = None
    _WebPushException = Exception


def _resolve_user_display_name(
    uid: Optional[str],
    is_guest: bool = True,
    fallback_name: Optional[str] = None,
) -> Optional[str]:
    if is_guest:
        return None

    clean_fallback = None
    if isinstance(fallback_name, str):
        stripped = " ".join(fallback_name.strip().split())
        if stripped:
            clean_fallback = stripped[:80]

    if not uid or not supabase:
        return clean_fallback

    try:
        res = (
            supabase.table("user_profiles")
            .select("display_name")
            .eq("user_id", uid)
            .limit(1)
            .execute()
        )
        rows = res.data or []
        if not rows:
            res = (
                supabase.table("user_profiles")
                .select("display_name")
                .eq("id", uid)
                .limit(1)
                .execute()
            )
            rows = res.data or []
        if rows:
            name = (rows[0].get("display_name") or "").strip()
            if name:
                return name[:80]
    except Exception as e:
        logging.warning(f"Kunde inte hämta display_name från user_profiles: {e}")

    try:
        auth_res = supabase.auth.admin.get_user_by_id(uid)
        u_obj = getattr(auth_res, "user", None)
        meta = getattr(u_obj, "user_metadata", None) or {}
        if isinstance(meta, dict):
            for k in ("display_name", "full_name", "name", "first_name"):
                val = str(meta.get(k) or "").strip()
                if val:
                    return val[:80]
    except Exception as e:
        logging.warning(f"Kunde inte hämta display_name från auth metadata: {e}")
    return clean_fallback


def _maybe_create_chat_reminder(user_message: str, auth_uid: Optional[str], is_guest: bool = True) -> Optional[Dict[str, Any]]:
    """
    Detekterar när en inloggad Premium-användare ber FALK sätta en påminnelse i chatten,
    beräknar svensk tid (Europe/Stockholm -> UTC) och sparar i user_reminders.
    Triggas aldrig för gäster.
    """
    if is_guest or not auth_uid or not supabase or not user_message:
        return None

    text = user_message.strip()
    if len(text) < 8 or len(text) > 320:
        return None

    lowered = text.lower()
    if any(skip in lowered for skip in ("vad vi pratade om", "vad jag sa", "påminner det här om")):
        return None

    has_trigger = bool(re.search(
        r"\b(påminn\s+mig|sätt\s+(?:en\s+)?påminnelse|skapa\s+(?:en\s+)?påminnelse|lägg\s+in\s+(?:en\s+)?påminnelse)\b",
        lowered,
    ))
    if not has_trigger:
        return None
    if text.endswith("?") and not re.search(r"^(kan|skulle|vill)\s+du\s+påminna\s+mig", lowered):
        return None

    try:
        from zoneinfo import ZoneInfo
        stockholm_tz = ZoneInfo("Europe/Stockholm")
    except Exception:
        stockholm_tz = timezone(timedelta(hours=1))

    now_local = datetime.now(stockholm_tz)
    due_local: Optional[datetime] = None

    rel_match = re.search(
        r"\bom\s+(\d{1,3})\s*(sekunder|sekund|sek|minuter|minut|min|timmar|timme|tim|h)\b",
        lowered,
    )
    clock_match = re.search(
        r"\b(?:kl\.?|klockan)\s*(\d{1,2})(?:[:.](\d{2}))?\b",
        lowered,
    )
    is_tomorrow = bool(re.search(r"\b(imorgon|i\s+morgon)\b", lowered))

    if rel_match:
        amount = max(1, int(rel_match.group(1)))
        unit = rel_match.group(2)
        if unit.startswith("sek"):
            due_local = now_local + timedelta(seconds=amount)
        elif unit.startswith("min"):
            due_local = now_local + timedelta(minutes=amount)
        else:
            due_local = now_local + timedelta(hours=amount)
    elif clock_match:
        hour = int(clock_match.group(1))
        minute = int(clock_match.group(2) or 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if is_tomorrow:
                candidate = candidate + timedelta(days=1)
            elif candidate <= now_local - timedelta(seconds=30):
                candidate = candidate + timedelta(days=1)
            due_local = candidate

    if due_local is None:
        due_local = (now_local + timedelta(hours=1)).replace(second=0, microsecond=0)

    cleaned = re.sub(
        r"^(?:hej\s+falk[,!.\s]*|falk[,!.\s]*)?(?:kan\s+du\s+|skulle\s+du\s+kunna\s+|vill\s+du\s+)?(?:påminna|påminn)\s+mig\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(
        r"^(?:sätt|skapa|lägg\s+in)\s+(?:en\s+)?påminnelse\s*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(
        r"\b(?:imorgon|i\s+morgon|idag|i\s+dag)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(
        r"\bom\s+\d{1,3}\s*(?:sekunder|sekund|sek|minuter|minut|min|timmar|timme|tim|h)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(
        r"\b(?:kl\.?|klockan)\s*\d{1,2}(?:[:.]\d{2})?\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"^(?:att|om|för\s+att)\s+", "", cleaned, flags=re.IGNORECASE).strip(" .!?,-")
    if not cleaned:
        cleaned = "Påminnelse från samtal med FALK"
    else:
        cleaned = cleaned[0].upper() + cleaned[1:]
    if len(cleaned) > 160:
        cleaned = cleaned[:157].rstrip() + "..."

    due_utc_iso = due_local.astimezone(timezone.utc).isoformat()
    local_label = due_local.strftime("%Y-%m-%d %H:%M")

    base_payload: Dict[str, Any] = {
        "user_id": auth_uid,
        "content": cleaned,
        "frequency": "once",
        "reminder_at": due_utc_iso,
        "remind_at": due_utc_iso,
    }
    saved_row: Dict[str, Any] = dict(base_payload)
    try:
        res = supabase.table("user_reminders").insert(base_payload).execute()
        if res.data:
            saved_row = dict(res.data[0])
    except Exception:
        try:
            alt_payload = {
                "user_id": auth_uid,
                "content": cleaned,
                "frequency": "once",
                "reminder_at": due_utc_iso,
            }
            res = supabase.table("user_reminders").insert(alt_payload).execute()
            if res.data:
                saved_row = dict(res.data[0])
        except Exception as e:
            logging.warning(f"Kunde inte spara chatt-påminnelse i user_reminders: {e}")
            return None

    saved_row.setdefault("content", cleaned)
    saved_row.setdefault("reminder_at", due_utc_iso)
    saved_row["local_time_label"] = local_label
    return saved_row


def _extract_goal_suggestion(user_message: str, is_guest: bool = True) -> Optional[Dict[str, str]]:
    """
    Identifierar om en inloggad användare i samtalet formulerar ett konkret mål
    eller åtagande så att gränssnittet kan erbjuda att spara det i Kompassen.
    Triggas aldrig för gäster.
    """
    if is_guest or not user_message:
        return None
    text = user_message.strip()
    if len(text) < 12 or len(text) > 260 or text.endswith("?"):
        return None

    lowered = text.lower()
    triggers = (
        "mitt mål är",
        "jag vill sätta som mål",
        "sätt ett mål",
        "spara som mål",
        "mitt nästa steg är att",
        "jag har bestämt mig för att",
        "jag ska börja",
        "jag vill börja",
        "jag vill uppnå",
    )
    if not any(t in lowered for t in triggers):
        return None

    area = "Personlig utveckling"
    area_keywords = (
        ("Hälsa och träning", ("träna", "sömn", "sova", "hälsa", "promenad", "springa", "vila", "återhämtning", "energi")),
        ("Jobb och karriär", ("jobb", "karriär", "chef", "arbete", "projekt", "företag", "studier")),
        ("Familj", ("familj", "barn", "förälder", "mamma", "pappa", "syskon")),
        ("Intim relation", ("partner", "relation", "kärlek", "sambo", "fru", "man", "dejta")),
        ("Finans", ("ekonomi", "spara", "pengar", "budget", "lön", "investera")),
        ("Spiritualitet", ("meditation", "mening", "syfte", "inre ro", "närvaro", "tacksamhet")),
    )
    for candidate_area, kws in area_keywords:
        if any(k in lowered for k in kws):
            area = candidate_area
            break

    cleaned_title = text.rstrip(".!").strip()
    if len(cleaned_title) > 110:
        cleaned_title = cleaned_title[:107].rstrip() + "..."
    return {"title": cleaned_title, "area": area}


def _get_push_auth_uid() -> Optional[str]:
    if not supabase:
        return None
    auth_header = (request.headers.get("Authorization") or "").strip()
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        user_resp = supabase.auth.get_user(token)
        user_obj = getattr(user_resp, "user", None)
        if user_obj and getattr(user_obj, "id", None):
            return str(user_obj.id)
    except Exception as e:
        logging.warning(f"Push auth-verifiering misslyckades: {e}")
    return None


def _send_web_push_to_user(user_id: str, title: str, body: str, url: str = "/", tag: str = "falk-reminder") -> int:
    if not _pywebpush_send or not supabase or not user_id:
        return 0
    vapid_private = (os.environ.get("VAPID_PRIVATE_KEY") or "").strip()
    vapid_subject = (os.environ.get("VAPID_SUBJECT") or "mailto:hej@wayjs.se").strip()
    if not vapid_private:
        return 0

    try:
        subs_res = (
            supabase.table("push_subscriptions")
            .select("id, endpoint, p256dh, auth")
            .eq("user_id", user_id)
            .execute()
        )
        subs = subs_res.data or []
    except Exception as e:
        logging.warning(f"Kunde inte hämta push_subscriptions för {user_id}: {e}")
        return 0

    sent_count = 0
    payload = json.dumps({
        "title": title,
        "body": body,
        "url": url,
        "tag": tag,
    }, ensure_ascii=False)

    for sub in subs:
        endpoint = sub.get("endpoint")
        p256dh = sub.get("p256dh")
        auth_key = sub.get("auth")
        if not endpoint or not p256dh or not auth_key:
            continue
        try:
            _pywebpush_send(
                subscription_info={
                    "endpoint": endpoint,
                    "keys": {"p256dh": p256dh, "auth": auth_key},
                },
                data=payload,
                vapid_private_key=vapid_private,
                vapid_claims={"sub": vapid_subject},
                ttl=3600,
            )
            sent_count += 1
        except _WebPushException as ex:
            status_code = getattr(getattr(ex, "response", None), "status_code", None)
            if status_code in (404, 410) and sub.get("id"):
                try:
                    supabase.table("push_subscriptions").delete().eq("id", sub["id"]).execute()
                except Exception:
                    pass
            else:
                logging.warning(f"WebPushException för {user_id}: {ex}")
        except Exception as e:
            logging.warning(f"Oväntat fel vid Web Push till {user_id}: {e}")
    return sent_count


@app.route("/api/push/vapid-public-key", methods=["GET"])
def get_vapid_public_key():
    pub = (os.environ.get("VAPID_PUBLIC_KEY") or "").strip()
    return jsonify({"status": "success", "publicKey": pub}), 200


@app.route("/api/push/subscribe", methods=["POST"])
def subscribe_web_push():
    uid = _get_push_auth_uid()
    if not uid:
        return jsonify({"status": "error", "message": "Inloggning krävs för push-notiser."}), 401

    data = request.get_json(silent=True) or {}
    sub = data.get("subscription") or data
    endpoint = (sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth_key = (keys.get("auth") or "").strip()
    user_agent = (request.headers.get("User-Agent") or "")[:250]

    if not endpoint or not p256dh or not auth_key:
        return jsonify({"status": "error", "message": "Ogiltig push-prenumeration."}), 400

    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = (
            supabase.table("push_subscriptions")
            .select("id")
            .eq("user_id", uid)
            .eq("endpoint", endpoint)
            .limit(1)
            .execute()
        )
        if existing.data:
            supabase.table("push_subscriptions").update({
                "p256dh": p256dh,
                "auth": auth_key,
                "user_agent": user_agent,
                "updated_at": now_iso,
            }).eq("id", existing.data[0]["id"]).execute()
        else:
            supabase.table("push_subscriptions").insert({
                "user_id": uid,
                "endpoint": endpoint,
                "p256dh": p256dh,
                "auth": auth_key,
                "user_agent": user_agent,
                "updated_at": now_iso,
            }).execute()
        return jsonify({"status": "success"}), 200
    except Exception as e:
        logging.error(f"Fel vid sparande av push-prenumeration: {e}")
        return jsonify({"status": "error", "message": "Kunde inte aktivera push-notiser."}), 500


@app.route("/api/push/unsubscribe", methods=["POST"])
def unsubscribe_web_push():
    uid = _get_push_auth_uid()
    if not uid:
        return jsonify({"status": "error", "message": "Inloggning krävs."}), 401

    data = request.get_json(silent=True) or {}
    endpoint = (data.get("endpoint") or "").strip()
    try:
        query = supabase.table("push_subscriptions").delete().eq("user_id", uid)
        if endpoint:
            query = query.eq("endpoint", endpoint)
        query.execute()
        return jsonify({"status": "success"}), 200
    except Exception as e:
        logging.error(f"Fel vid avregistrering av push-prenumeration: {e}")
        return jsonify({"status": "error", "message": "Kunde inte stänga av push-notiser."}), 500


_sent_push_reminder_keys = set()


def _parse_utc_timestamp(raw_val: Any) -> Optional[datetime]:
    if not raw_val:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _reminder_push_worker_loop() -> None:
    lock_fd = None
    if _falk_fcntl is not None:
        import os
        import stat

        lock_fd = None
        raw_lock_fd = None

        try:
            raw_lock_fd = os.open(
                '/tmp/falk_push_worker.lock',
                os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600
            )

            lock_info = os.fstat(raw_lock_fd)

            if not stat.S_ISREG(lock_info.st_mode):
                raise PermissionError("Invalid reminder lock file")

            if lock_info.st_uid != os.geteuid():
                raise PermissionError("Invalid reminder lock owner")

            if lock_info.st_nlink != 1:
                raise PermissionError("Invalid reminder lock link count")

            if stat.S_IMODE(lock_info.st_mode) != 0o600:
                os.fchmod(raw_lock_fd, 0o600)

            if stat.S_IMODE(os.fstat(raw_lock_fd).st_mode) != 0o600:
                raise PermissionError("Unsafe reminder lock permissions")

            lock_fd = os.fdopen(raw_lock_fd, 'w')
            raw_lock_fd = None

            _falk_fcntl.flock(lock_fd.fileno(), _falk_fcntl.LOCK_EX | _falk_fcntl.LOCK_NB)

            if 'w'.startswith("w"):
                lock_fd.truncate(0)

        except Exception:
            if lock_fd is not None:
                lock_fd.close()
            if raw_lock_fd is not None:
                os.close(raw_lock_fd)
            return

    while True:
        try:
            if supabase and _pywebpush_send and (os.environ.get("VAPID_PRIVATE_KEY") or "").strip():
                now_utc = datetime.now(timezone.utc)
                res = supabase.table("user_reminders").select("*").limit(200).execute()
                for row in (res.data or []):
                    if row.get("is_completed") is True:
                        continue
                    status_val = str(row.get("status") or "active").lower()
                    if status_val in ("completed", "done", "dismissed", "cancelled"):
                        continue

                    raw_due = (
                        row.get("reminder_at")
                        or row.get("remind_at")
                        or row.get("due_at")
                        or row.get("next_trigger_at")
                        or row.get("scheduled_at")
                    )
                    due_dt = _parse_utc_timestamp(raw_due)
                    if not due_dt:
                        continue

                    # Skicka endast för påminnelser som förfallit inom senaste 15 min (undviker historik-spam)
                    delta_sec = (now_utc - due_dt).total_seconds()
                    if delta_sec < 0 or delta_sec > 900:
                        continue

                    rem_id = str(row.get("id") or "")
                    uid = str(row.get("user_id") or "")
                    dedup_key = f"{rem_id}:{due_dt.isoformat()}"
                    if not rem_id or not uid or dedup_key in _sent_push_reminder_keys:
                        continue

                    content_txt = (row.get("content") or "").strip()
                    title_txt = (row.get("title") or row.get("text") or content_txt or "Påminnelse från FALK").strip()
                    body_txt = (row.get("context") or row.get("description") or content_txt or "Dags att stanna upp och reflektera.").strip()
                    _sent_push_reminder_keys.add(dedup_key)
                    if len(_sent_push_reminder_keys) > 2000:
                        _sent_push_reminder_keys.clear()

                    _send_web_push_to_user(
                        user_id=uid,
                        title=f"FALK · {title_txt[:60]}",
                        body=body_txt[:160],
                        url="/",
                        tag=f"falk-rem-{rem_id}",
                    )
        except Exception as e:
            logging.warning(f"Reminder push worker-varv felade: {e}")
        time.sleep(45)


def _start_reminder_push_worker() -> None:
    if os.environ.get("FALK_DISABLE_PUSH_WORKER") == "1":
        return
    t = threading.Thread(target=_reminder_push_worker_loop, daemon=True, name="falk-push-worker")
    t.start()


_start_reminder_push_worker()
# === END FALK_STEP4_PUSH_AND_PROFILE_PATCH ===

# === START FALK_MODERATOR_ROOMS_AND_META ===
import fcntl
import json as _mod_json
import re as _mod_re
import secrets as _mod_secrets
from pathlib import Path as _ModPath

_MOD_ROOM_DIR = _ModPath("/tmp/falk_mod_rooms")
_MOD_ROOM_TTL_SEC = 4 * 3600  # 4 timmar max livslängd i flyktigt minne/tmp
_MOD_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _default_moderator_meta() -> dict:
    return {
        "phase": "TRYGGHET",
        "next_speaker": "",
        "overlap_event": None,
        "perspective_triangle": {
            "part_1_need": "",
            "part_2_need": "",
            "shared_ground": "",
            "core_question": "",
        },
        "compass_summary": None,
    }


def _parse_moderator_reply_meta(reply_text: str):
    text = str(reply_text or "")
    meta = _default_moderator_meta()
    pattern = _mod_re.compile(r"<<<MODERATOR_META>>>\s*(\{.*?\})\s*<<<END_MODERATOR_META>>>", _mod_re.DOTALL)
    match = pattern.search(text)
    if match:
        raw_json = match.group(1).strip()
        clean_text = (text[:match.start()] + text[match.end():]).strip()
        try:
            parsed = _mod_json.loads(raw_json)
            if isinstance(parsed, dict):
                phase = str(parsed.get("phase") or "TRYGGHET").strip().upper()
                if phase in {"TRYGGHET", "FÖRSTÅELSE", "PERSPEKTIV", "KLARHET", "NÄSTA_STEG"}:
                    meta["phase"] = phase
                next_sp = " ".join(str(parsed.get("next_speaker") or "").split()).strip()[:60]
                if next_sp:
                    meta["next_speaker"] = next_sp
                tri = parsed.get("perspective_triangle")
                if isinstance(tri, dict):
                    meta["perspective_triangle"] = {
                        "part_1_need": str(tri.get("part_1_need") or "").strip()[:140],
                        "part_2_need": str(tri.get("part_2_need") or "").strip()[:140],
                        "shared_ground": str(tri.get("shared_ground") or "").strip()[:160],
                        "core_question": str(tri.get("core_question") or "").strip()[:160],
                    }
                cs = parsed.get("compass_summary")
                if isinstance(cs, dict):
                    steps = cs.get("next_steps")
                    meta["compass_summary"] = {
                        "understood": str(cs.get("understood") or "").strip()[:400],
                        "most_important": str(cs.get("most_important") or "").strip()[:400],
                        "missing_perspective": str(cs.get("missing_perspective") or "").strip()[:400],
                        "most_true_now": str(cs.get("most_true_now") or "").strip()[:400],
                        "next_steps": [str(s).strip()[:200] for s in steps[:4]] if isinstance(steps, list) else [],
                    }
        except Exception as parse_err:
            logging.warning(f"Kunde inte parsa MODERATOR_META JSON: {parse_err}")
        return clean_text, meta
    # Fallback om markörer delvis läckt
    clean_text = _mod_re.sub(r"<<<(?:END_)?MODERATOR_META>>>.*", "", text, flags=_mod_re.DOTALL).strip()
    return clean_text, meta


def _sanitize_room_code(code: str) -> str:
    cleaned = "".join(ch for ch in str(code or "").upper().strip() if ch in _MOD_CODE_ALPHABET)
    return cleaned[:8]


def _ensure_private_mod_directory(directory) -> None:
    import os
    import stat

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    fd = os.open(
        directory,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    )
    try:
        info = os.fstat(fd)

        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError("Invalid moderator directory")

        if info.st_uid != os.geteuid():
            raise PermissionError("Invalid moderator directory owner")

        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)

        verified = os.fstat(fd)

        if stat.S_IMODE(verified.st_mode) != 0o700:
            raise PermissionError("Unsafe moderator directory permissions")
    finally:
        os.close(fd)


def _ensure_mod_room_dir() -> None:
    _ensure_private_mod_directory(_MOD_ROOM_DIR)
    now = time.time()
    try:
        for p in _MOD_ROOM_DIR.glob("*.json"):
            try:
                if now - p.stat().st_mtime > _MOD_ROOM_TTL_SEC:
                    with _mod_room_lock(p.stem, blocking=False) as acquired:
                        if not acquired:
                            continue
                        if time.time() - p.stat().st_mtime > _MOD_ROOM_TTL_SEC:
                            p.unlink(missing_ok=True)
            except Exception:
                import logging
                logging.getLogger("falk.moderator").warning("FALK_MOD_TTL_CLEANUP_FAILED")
    except Exception:
        import logging
        logging.getLogger("falk.moderator").warning("FALK_MOD_TTL_SCAN_FAILED")


def _mod_room_file(code: str) -> _ModPath:
    return _MOD_ROOM_DIR / f"{code}.json"


def _mod_room_lock(code: str, blocking: bool = True):
    from contextlib import contextmanager
    import hashlib
    import os

    @contextmanager
    def acquire():
        _ensure_private_mod_directory(_MOD_ROOM_DIR)
        lock_dir = _MOD_ROOM_DIR / ".locks"
        _ensure_private_mod_directory(lock_dir)

        digest = hashlib.sha256(code.encode("utf-8")).digest()
        slot = int.from_bytes(digest[:2], "big") % 256
        lock_path = lock_dir / f"{slot:03d}.lock"

        fd = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )

        try:
            flags = fcntl.LOCK_EX
            if not blocking:
                flags |= fcntl.LOCK_NB

            try:
                fcntl.flock(fd, flags)
            except BlockingIOError:
                if blocking:
                    raise
                yield False
                return

            try:
                yield True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    return acquire()


def _mod_room_revision(room: dict) -> str:
    import hashlib

    canonical = _mod_json.dumps(
        room,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    return hashlib.sha256(canonical).hexdigest()


def _reserve_mod_room_ai(room: dict, kind: str):
    """Reserve an AI operation while the caller holds the room lock."""
    if kind not in {"checkin", "overlap", "message"}:
        raise ValueError("Invalid moderator AI operation")

    now = time.time()
    existing = room.get("_ai_operation")

    if isinstance(existing, dict):
        if float(existing.get("expires_at") or 0) > now:
            return None

    operation_id = _mod_secrets.token_urlsafe(24)

    room["_ai_operation"] = {
        "operation_id": operation_id,
        "kind": kind,
        "expires_at": now + 180,
    }

    return operation_id


def _release_mod_room_ai(
    code: str,
    operation_id: str,
) -> bool:
    if not operation_id:
        return False

    with _mod_room_lock(code):
        room = _read_mod_room(code)

        if room is None:
            return False

        operation = room.get("_ai_operation")

        if not isinstance(operation, dict):
            return False

        if operation.get("operation_id") != operation_id:
            return False

        room.pop("_ai_operation", None)
        _write_mod_room(code, room)

        return True


def _normalize_mod_room_safety_context(context_type: str = "private") -> str:
    """Normalisera kontexten for delad modereringssakerhet."""
    raw = str(context_type or "couple").strip().lower()

    return "team" if any(
        key in raw
        for key in ("team", "org", "b2b", "work", "ledn")
    ) else "couple"


def _assess_mod_room_safety(
    content: str,
    context_type: str = "private",
) -> dict:
    try:
        from safety_guardrails import evaluate_relational_moderation_safety

        decision = evaluate_relational_moderation_safety(
            content,
            context_type=_normalize_mod_room_safety_context(context_type),
        )

        if (
            not isinstance(decision, dict)
            or type(decision.get("block_shared_moderation")) is not bool
        ):
            raise ValueError("Invalid safety decision")

    except Exception:
        raise RuntimeError(
            "Moderator safety assessment unavailable"
        ) from None

    return {
        "block_shared_moderation": decision["block_shared_moderation"],
    }


def _apply_mod_room_safety_pause(room: dict) -> bool:
    """Apply a safety pause to room data while the caller holds the room lock."""
    changed = room.get("moderation_paused") is not True

    room["moderation_paused"] = True

    if "_ai_operation" in room:
        room.pop("_ai_operation")
        changed = True

    checkins = room.get("private_checkins")

    if isinstance(checkins, dict):
        for key in ("part_1_text", "part_2_text"):
            if key in checkins and checkins[key] != "":
                checkins[key] = ""
                changed = True

    return changed


def _persist_mod_room_safety_pause(
    code: str,
    expected_host_token: str,
    safety_decision: dict,
) -> str:
    if (
        not isinstance(safety_decision, dict)
        or safety_decision.get("block_shared_moderation") is not True
    ):
        return "clear"

    if not expected_host_token:
        return "conflict"

    with _mod_room_lock(code):
        current = _read_mod_room(code)

        if current is None:
            return "missing"

        if current.get("host_token") != expected_host_token:
            return "conflict"

        was_paused = current.get("moderation_paused") is True

        if _apply_mod_room_safety_pause(current):
            _write_mod_room(code, current)

        return "already_paused" if was_paused else "paused"


def _mod_room_ai_failure_response(code: str, room_data: dict):
    with _mod_room_lock(code):
        current = _read_mod_room(code)

        if current is None:
            return jsonify({
                "status": "error",
                "code": "ROOM_NOT_FOUND",
                "message": "Rummet hittades inte eller har löpt ut.",
            }), 404

        if (
            not current.get("host_token")
            or any(
                current.get(field) != room_data.get(field)
                for field in ("host_token", "room_code", "created_at")
            )
        ):
            return jsonify({
                "status": "error",
                "code": "AI_OPERATION_CONFLICT",
                "message": "Samtalet har förändrats under FALK:s bearbetning.",
            }), 409

        if current.get("moderation_paused") is True:
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
            }), 409

        return jsonify({
            "status": "error",
            "code": "AI_PROCESSING_UNAVAILABLE",
            "message": "FALK kunde inte slutföra bearbetningen. Uppdatera samtalets status innan du försöker igen.",
        }), 503


def _complete_mod_room_ai(
    code: str,
    operation_id: str,
    expected_revision: str,
    room_data: dict,
) -> str:
    if not operation_id:
        return "conflict"

    with _mod_room_lock(code):
        current = _read_mod_room(code)

        if current is None:
            return "missing"

        if not current.get("host_token"):
            return "conflict"

        for field in ("host_token", "room_code", "created_at"):
            if current.get(field) != room_data.get(field):
                return "conflict"

        if current.get("moderation_paused") is True:
            return "paused"

        operation = current.get("_ai_operation")

        if not isinstance(operation, dict):
            return "conflict"

        if operation.get("operation_id") != operation_id:
            return "conflict"

        if float(operation.get("expires_at") or 0) <= time.time():
            return "expired"


        if _mod_room_revision(current) != expected_revision:
            return "conflict"

        completed = dict(room_data)
        completed.pop("_ai_operation", None)
        completed["room_version"] = current.get("room_version", 0)

        _write_mod_room(code, completed)
        room_data["room_version"] = completed["room_version"]
        return "committed"


def _commit_mod_room_revision(
    code: str,
    expected_revision: str,
    room_data: dict,
) -> str:
    with _mod_room_lock(code):
        current = _read_mod_room(code)

        if current is None:
            return "missing"

        if _mod_room_revision(current) != expected_revision:
            return "conflict"

        room_data["room_version"] = current.get("room_version", 0)
        _write_mod_room(code, room_data)
        return "committed"


def _read_mod_room(code: str):
    _ensure_mod_room_dir()
    fp = _mod_room_file(code)
    if not fp.exists():
        return None
    try:
        with fp.open("r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            data = _mod_json.load(f)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        if time.time() - float(data.get("created_at") or 0) > _MOD_ROOM_TTL_SEC:
            fp.unlink(missing_ok=True)
            return None
        return data
    except Exception:
        return None


def _write_mod_room(code: str, room_data: dict) -> None:
    import os
    import tempfile

    _ensure_mod_room_dir()
    fp = _mod_room_file(code)
    temp_path = None

    # Anropare ska halla befintligt rumslas.
    next_version = int(room_data.get("room_version", 0)) + 1
    persisted_room = dict(room_data)
    persisted_room["room_version"] = next_version

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=fp.parent,
            prefix=".mod_room_",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = f.name
            _mod_json.dump(persisted_room, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())

        os.replace(temp_path, fp)
        temp_path = None
        room_data["room_version"] = next_version
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass


def _delete_mod_room(code: str) -> bool:
    # Anropare ska halla befintligt rumslas.
    fp = _mod_room_file(code)

    try:
        fp.unlink(missing_ok=True)
    except OSError:
        return False

    # Endast verifierad franvaro raknas som lyckad radering.
    try:
        fp.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False

    return False


def _verify_premium_host_from_request():
    auth_header = request.headers.get("Authorization") or ""
    if not auth_header.startswith("Bearer ") or not supabase:
        return None
    token = auth_header.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        user_resp = supabase.auth.get_user(token)
        user_obj = getattr(user_resp, "user", None)
        uid = getattr(user_obj, "id", None) if user_obj else None
        if not uid:
            return None
        prof = (
            supabase.table("user_profiles")
            .select("is_premium")
            .eq("user_id", uid)
            .limit(1)
            .execute()
        )
        rows = prof.data or []
        if rows and bool(rows[0].get("is_premium")):
            return str(uid)
    except Exception as e:
        logging.warning(f"Moderator host auth check misslyckades: {e}")
    return None


def _resolve_room_next_role(room: dict, current_role: str = "") -> str:
    if current_role == "part_1":
        return "part_2"
    if current_role == "part_2":
        return "part_1"
    counts = room.get("speaker_counts") or {"part_1": 0, "part_2": 0}
    c1 = int(counts.get("part_1") or 0)
    c2 = int(counts.get("part_2") or 0)
    return "part_2" if c2 < c1 else "part_1"


def _draw_room_overlap_winner(room: dict) -> dict:
    p1_name = room.get("part_1_name", "Part 1")
    p2_name = room.get("part_2_name", "Part 2")
    pair = [("part_1", p1_name), ("part_2", p2_name)]
    winner, deferred = _mod_secrets.SystemRandom().sample(pair, 2)
    return {
        "id": _mod_secrets.token_hex(4),
        "selected_role": winner[0],
        "selected_speaker": winner[1],
        "deferred_role": deferred[0],
        "deferred_speaker": deferred[1],
        "ts": int(time.time() * 1000),
    }


def _serialize_mod_room_public(room: dict, viewer_role: str = "") -> dict:
    # Exponerar ALDRIG råa enskilda incheckningstexter för motparten
    checkins = room.get("private_checkins") or {}
    p1_name = room.get("part_1_name", "Part 1")
    p2_name = room.get("part_2_name", "Part 2")
    active_role = room.get("active_turn_role") or "part_1"
    if active_role not in {"part_1", "part_2"}:
        active_role = "part_1"
    active_speaker = p2_name if active_role == "part_2" else p1_name
    return {
        "room_code": room.get("room_code"),
        "room_version": int(room.get("room_version", 0)),
        "context": room.get("context", "private"),
        "part_1_name": p1_name,
        "part_2_name": p2_name,
        "guest_joined": bool(room.get("guest_joined")),
        "moderation_paused": room.get("moderation_paused") is True,
        "active_turn_role": active_role,
        "active_turn_speaker": active_speaker,
        "last_speaker_role": room.get("last_speaker_role") or "",
        "overlap_event": room.get("overlap_event"),
        "checkin_status": {
            "part_1_submitted": bool(checkins.get("part_1_done")),
            "part_2_submitted": bool(checkins.get("part_2_done")),
            "synthesized": bool(checkins.get("synthesized")),
        },
        "messages": room.get("messages") or [],
        # Endast den egna deltagarens mottagningsidentiteter.
        "received_message_ids": [
            key.split(":", 1)[1]
            for key in (room.get("_message_receipts") or {})
            if isinstance(key, str)
            and viewer_role in {"part_1", "part_2"}
            and key.startswith(f"{viewer_role}:")
        ],
        "moderator_meta": room.get("moderator_meta") or _default_moderator_meta(),
        "speaker_counts": room.get("speaker_counts") or {"part_1": 0, "part_2": 0},
        "expires_at": int((room.get("created_at") or time.time()) + _MOD_ROOM_TTL_SEC),
        "viewer_role": viewer_role,
    }


def _run_moderator_room_falk_turn(
    room: dict,
    is_checkin_synthesis: bool = False,
    final_compass: bool = False,
    current_role: str = "",
    overlap_event: dict = None,
):
    if room.get("moderation_paused") is True:
        raise RuntimeError("Shared moderation is paused")

    convo = []
    for m in (room.get("messages") or [])[-24:]:
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if role == "falk":
            convo.append({"role": "assistant", "content": content})
        else:
            speaker = str(m.get("speaker_name") or ("Part 1" if role == "part_1" else "Part 2")).strip()
            convo.append({"role": "user", "content": f"[{speaker}]: {content}"})

    p1_name = room.get("part_1_name", "Part 1")
    p2_name = room.get("part_2_name", "Part 2")
    current_speaker_name = (
        (p1_name if current_role == "part_1" else p2_name)
        if current_role in {"part_1", "part_2"}
        else ""
    )

    if isinstance(overlap_event, dict) and overlap_event.get("selected_speaker"):
        next_role = overlap_event.get("selected_role") or _resolve_room_next_role(room, current_role)
        next_speaker_name = overlap_event["selected_speaker"]
    else:
        next_role = _resolve_room_next_role(room, current_role)
        next_speaker_name = p2_name if next_role == "part_2" else p1_name

    default_prompt_msg = (
        f"Röstavbrott upptäckt mellan {p1_name} och {p2_name}. Lottat ord: {next_speaker_name}."
        if overlap_event
        else "Syntetisera parternas enskilda incheckning."
    )
    latest_user_msg = convo[-1]["content"] if convo and convo[-1]["role"] == "user" else default_prompt_msg
    rel_context_type = _normalize_mod_room_safety_context(room.get("context"))
    from safety_guardrails import evaluate_relational_moderation_safety as _eval_rel_safety
    if not callable(_eval_rel_safety):
        raise RuntimeError("Moderator safety assessment unavailable")

    if callable(_eval_rel_safety):
        rel_eval = _eval_rel_safety(latest_user_msg, context_type=rel_context_type)

        if (
            not isinstance(rel_eval, dict)
            or type(rel_eval.get("block_shared_moderation")) is not bool
        ):
            raise RuntimeError("Moderator safety assessment unavailable")
        if isinstance(rel_eval, dict) and rel_eval.get("block_shared_moderation"):
            pause_result = _persist_mod_room_safety_pause(
                room.get("room_code"),
                room.get("host_token"),
                rel_eval,
            )

            if pause_result not in {"paused", "already_paused"}:
                raise RuntimeError("Moderator safety pause could not be persisted")

            pause_msg = (
                "Samtalet pausas i gemensamt modereringsläge på grund av signaler om hot, tvång eller otrygghet. "
                "Fortsätt inte gemensam förhandling här – sök stöd hos professionell hjälp eller stödlinje (t.ex. 112 vid akut fara)."
            )
            room["moderation_paused"] = True
            room["messages"].append({
                "id": _mod_secrets.token_hex(6),
                "role": "falk",
                "speaker_name": "FALK",
                "content": pause_msg,
                "ts": int(time.time() * 1000),
            })
            room["moderator_meta"] = {
                "moderation_paused": True,
                "next_speaker": None,
            }
            return
    sys_prompt = build_falk_system_prompt(
        user_message=latest_user_msg,
        current_stage="EXPLORATION",
        is_guest=False,
        focus_sliders={},
        user_context_memories=[],
        compass_summary=None,
        response_variant="default",
        b2b_context=None,
        session_mode={
            "track": "moderator",
            "context": room.get("context", "private"),
            "check_in_synthesis": is_checkin_synthesis,
            "participants": [p1_name, p2_name],
            "current_speaker": current_speaker_name,
            "next_speaker": next_speaker_name,
            "overlap_event": overlap_event,
        },
        final_compass=final_compass,
        is_new_session=(len(convo) <= 1),
        user_name=f"{p1_name} & {p2_name}",
    )
    raw = _call_llm(sys_prompt, convo or [{"role": "user", "content": latest_user_msg}])
    prev_falk = next((m["content"] for m in reversed(convo) if m["role"] == "assistant"), None)
    filtered = _apply_gate_filter(
        raw,
        latest_user_msg,
        "EXPLORATION",
        sys_prompt,
        is_guest=False,
        previous_assistant_response=prev_falk,
    )
    clean_reply, meta = _parse_moderator_reply_meta(filtered)

    if isinstance(overlap_event, dict) and overlap_event.get("selected_speaker"):
        resolved_role = overlap_event.get("selected_role") or next_role
        meta["next_speaker"] = overlap_event["selected_speaker"]
        meta["overlap_event"] = overlap_event
    else:
        parsed_next = str(meta.get("next_speaker") or "").strip().lower()
        if parsed_next == p2_name.strip().lower():
            resolved_role = "part_2"
            meta["next_speaker"] = p2_name
        elif parsed_next == p1_name.strip().lower():
            resolved_role = "part_1"
            meta["next_speaker"] = p1_name
        else:
            resolved_role = next_role
            meta["next_speaker"] = next_speaker_name

    room["active_turn_role"] = resolved_role
    room["messages"].append({
        "id": _mod_secrets.token_hex(6),
        "role": "falk",
        "speaker_name": "FALK",
        "content": clean_reply,
        "ts": int(time.time() * 1000),
    })

    room["moderator_meta"] = meta


@app.route("/api/moderator/room", methods=["POST"])
def create_moderator_room():
    host_uid = _verify_premium_host_from_request()
    if not host_uid:
        return jsonify({
            "status": "error",
            "code": "PREMIUM_REQUIRED",
            "message": "Endast inloggade FALK Premium-användare kan skapa delade moderatorrum.",
        }), 403

    payload = request.get_json(silent=True) or {}
    context = "b2b" if str(payload.get("context") or "").strip().lower() == "b2b" else "private"
    part_1_name = str(payload.get("part_1_name") or "Part 1").strip()[:40] or "Part 1"
    part_2_name = str(payload.get("part_2_name") or "Part 2").strip()[:40] or "Part 2"

    _ensure_mod_room_dir()
    room_code = ""
    for _ in range(12):
        candidate = "".join(_mod_secrets.choice(_MOD_CODE_ALPHABET) for _ in range(6))
        with _mod_room_lock(candidate):
            if _mod_room_file(candidate).exists():
                continue
            room_code = candidate
            host_token = _mod_secrets.token_urlsafe(24)
            room_data = {
                "room_code": room_code,
                "created_at": time.time(),
                "context": context,
                "part_1_name": part_1_name,
                "part_2_name": part_2_name,
                "host_token": host_token,
                "guest_token": "",
                "guest_joined": False,
                "private_checkins": {
                    "part_1_text": "",
                    "part_2_text": "",
                    "part_1_done": False,
                    "part_2_done": False,
                    "synthesized": False,
                },
                "active_turn_role": "part_1",
                "last_speaker_role": "",
                "overlap_event": None,
                "messages": [],
                "moderator_meta": _default_moderator_meta(),
                "speaker_counts": {"part_1": 0, "part_2": 0},
            }
            _write_mod_room(room_code, room_data)
            break
    if not room_code:
        return jsonify({"status": "error", "message": "Kunde inte generera rumskod."}), 500
    return jsonify({
        "status": "success",
        "participant_token": host_token,
        "role": "part_1",
        "room": _serialize_mod_room_public(room_data, viewer_role="part_1"),
    }), 201


@app.route("/api/moderator/room/<room_code>", methods=["GET"])
def get_moderator_room(room_code):
    code = _sanitize_room_code(room_code)
    with _mod_room_lock(code):
        room = _read_mod_room(code)
        if not room:
            # Tillfalliga lasfel far inte ogiltigforklara en session.
            try:
                _mod_room_file(code).lstat()
            except FileNotFoundError:
                return jsonify({"status": "error", "code": "ROOM_NOT_FOUND", "message": "Rummet hittades inte eller har löpt ut."}), 404
            except OSError:
                pass

            return jsonify({
                "status": "error",
                "code": "ROOM_STATE_UNAVAILABLE",
                "message": "Samtalsrummet är tillfälligt otillgängligt.",
            }), 503

        token = str(request.headers.get("X-Moderator-Token") or request.args.get("token") or "").strip()
        viewer_role = ""
        if token and token == room.get("host_token"):
            viewer_role = "part_1"
        elif token and token == room.get("guest_token"):
            viewer_role = "part_2"
        else:
            return jsonify({"status": "error", "code": "UNAUTHORIZED_PARTICIPANT", "message": "Ogiltig deltagarnyckel."}), 403

        return jsonify({
            "status": "success",
            "room": _serialize_mod_room_public(room, viewer_role=viewer_role),
        }), 200


@app.route("/api/moderator/room/<room_code>/join", methods=["POST"])
def join_moderator_room(room_code):
    code = _sanitize_room_code(room_code)
    with _mod_room_lock(code):
        room = _read_mod_room(code)
        if not room:
            return jsonify({"status": "error", "code": "ROOM_NOT_FOUND", "message": "Rummet hittades inte eller har löpt ut."}), 404

        payload = request.get_json(silent=True) or {}
        guest_name = str(payload.get("guest_name") or room.get("part_2_name") or "Part 2").strip()[:40] or "Part 2"
        existing_token = str(payload.get("participant_token") or "").strip()

        if existing_token and existing_token == room.get("guest_token"):
            room["part_2_name"] = guest_name
            _write_mod_room(code, room)
            return jsonify({
                "status": "success",
                "participant_token": existing_token,
                "role": "part_2",
                "room": _serialize_mod_room_public(room, viewer_role="part_2"),
            }), 200

        if room.get("guest_token"):
            return jsonify({"status": "error", "code": "UNAUTHORIZED_PARTICIPANT", "message": "Gästplatsen är redan upptagen. Giltig deltagarnyckel krävs för återanslutning."}), 403

        guest_token = _mod_secrets.token_urlsafe(24)
        room["guest_token"] = guest_token
        room["guest_joined"] = True
        room["part_2_name"] = guest_name
        _write_mod_room(code, room)

        return jsonify({
            "status": "success",
            "participant_token": guest_token,
            "role": "part_2",
            "room": _serialize_mod_room_public(room, viewer_role="part_2"),
        }), 200


@app.route("/api/moderator/room/<room_code>/checkin", methods=["POST"])
def submit_moderator_room_checkin(room_code):
    code = _sanitize_room_code(room_code)
    from copy import deepcopy

    with _mod_room_lock(code):
        room = _read_mod_room(code)
        if not room:
            return jsonify({"status": "error", "code": "ROOM_NOT_FOUND", "message": "Rummet hittades inte eller har löpt ut."}), 404

        payload = request.get_json(silent=True) or {}
        token = str(payload.get("participant_token") or request.headers.get("X-Moderator-Token") or "").strip()
        private_text = str(payload.get("private_text") or "").strip()[:2000]
        force_synthesize = bool(payload.get("force_synthesize"))

        role = ""
        if token and token == room.get("host_token"):
            role = "part_1"
        elif token and token == room.get("guest_token"):
            role = "part_2"
        else:
            return jsonify({"status": "error", "code": "UNAUTHORIZED_PARTICIPANT", "message": "Ogiltig deltagarnyckel."}), 403

        if room.get("moderation_paused") is True:
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 409

        if private_text:
            try:
                safety_decision = _assess_mod_room_safety(
                    private_text,
                    context_type=room.get("context") or "private",
                )
            except RuntimeError:
                return jsonify({
                    "status": "error",
                    "code": "SAFETY_ASSESSMENT_UNAVAILABLE",
                    "message": "Trygghetskontrollen är tillfälligt otillgänglig. Ditt privata underlag har inte sparats.",
                }), 503

            if safety_decision["block_shared_moderation"]:
                _apply_mod_room_safety_pause(room)
                _write_mod_room(code, room)

                return jsonify({
                    "status": "error",
                    "code": "MODERATION_PAUSED",
                    "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
                    "room": _serialize_mod_room_public(room, viewer_role=role),
                }), 409

        checkins = room.setdefault("private_checkins", {})
        if private_text and checkins.get("synthesized"):
            return jsonify({
                "status": "error",
                "code": "CHECKIN_ALREADY_SYNTHESIZED",
                "message": "Den privata incheckningen ar avslutad. Ny privat text har inte sparats.",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 409

        if private_text:
            checkins[f"{role}_text"] = private_text
            checkins[f"{role}_done"] = True

        both_ready = bool(checkins.get("part_1_done")) and bool(checkins.get("part_2_done"))

        if not (
            (both_ready or (force_synthesize and role == "part_1"))
            and not checkins.get("synthesized")
        ):
            _write_mod_room(code, room)
            return jsonify({
                "status": "success",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 200

        try:
            for checkin_key in ("part_1_text", "part_2_text"):
                stored_text = str(checkins.get(checkin_key) or "").strip()

                if not stored_text:
                    continue

                safety_decision = _assess_mod_room_safety(
                    stored_text,
                    context_type=room.get("context") or "private",
                )

                if safety_decision["block_shared_moderation"]:
                    _apply_mod_room_safety_pause(room)
                    _write_mod_room(code, room)

                    return jsonify({
                        "status": "error",
                        "code": "MODERATION_PAUSED",
                        "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
                        "room": _serialize_mod_room_public(room, viewer_role=role),
                    }), 409

        except RuntimeError:
            return jsonify({
                "status": "error",
                "code": "SAFETY_ASSESSMENT_UNAVAILABLE",
                "message": "Trygghetskontrollen är tillfälligt otillgänglig. Syntesen har inte genomförts.",
            }), 503

        operation_id = _reserve_mod_room_ai(room, "checkin")

        if not operation_id:
            _write_mod_room(code, room)
            return jsonify({
                "status": "error",
                "code": "AI_OPERATION_BUSY",
                "message": "Underlaget har sparats. FALK bearbetar redan samtalet.",
            }), 409

        _write_mod_room(code, room)
        expected_revision = _mod_room_revision(room)

    try:
        p1_raw = str(checkins.get("part_1_text") or "(Ej inskickad)").strip()
        p2_raw = str(checkins.get("part_2_text") or "(Ej inskickad)").strip()
        synth_instruction = (
            f"ENSKILD FÖRBEREDELSE (KONFIDENTIELLT UNDERLAG – ÅTERGE EJ ORDAGRANT):\n"
            f"- {room.get('part_1_name', 'Part 1')} delade enskilt: {p1_raw}\n"
            f"- {room.get('part_2_name', 'Part 2')} delade enskilt: {p2_raw}\n\n"
            "Översätt nu bådas utsagor till underliggande mänskliga behov och gemensam riktning utan att citera eller avslöja anklagelser, och öppna det gemensamma samtalet."
        )

        temp_room = deepcopy(room)
        temp_room["messages"] = list(room.get("messages") or []) + [{
            "role": "part_1",
            "speaker_name": "System (Enskild incheckning)",
            "content": synth_instruction,
        }]

        try:
            _run_moderator_room_falk_turn(
                temp_room,
                is_checkin_synthesis=True,
                final_compass=False,
            )
        except Exception:
            return _mod_room_ai_failure_response(code, room)

        room["messages"] = [
            m for m in temp_room["messages"]
            if m.get("speaker_name") != "System (Enskild incheckning)"
        ]

        room["moderator_meta"] = (
            temp_room.get("moderator_meta") or room["moderator_meta"]
        )

        if not temp_room.get("moderation_paused"):
            checkins["part_1_text"] = ""
            checkins["part_2_text"] = ""
            checkins["synthesized"] = True

        result = _complete_mod_room_ai(
            code,
            operation_id,
            expected_revision,
            room,
        )

        if result == "missing":
            return jsonify({
                "status": "error",
                "code": "ROOM_NOT_FOUND",
                "message": "Rummet hittades inte eller har löpt ut.",
            }), 404

        if result == "paused":
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
            }), 409

        if result != "committed":
            return jsonify({
                "status": "error",
                "code": "AI_OPERATION_CONFLICT",
                "message": "Samtalet har förändrats. Underlaget är sparat om rummet fortfarande finns.",
            }), 409

        return jsonify({
            "status": "success",
            "room": _serialize_mod_room_public(room, viewer_role=role),
        }), 200

    finally:
        _release_mod_room_ai(code, operation_id)


@app.route("/api/moderator/room/<room_code>/overlap", methods=["POST"])
def resolve_moderator_room_overlap(room_code):
    code = _sanitize_room_code(room_code)
    with _mod_room_lock(code):
        room = _read_mod_room(code)
        if not room:
            return jsonify({"status": "error", "code": "ROOM_NOT_FOUND", "message": "Rummet hittades inte eller har löpt ut."}), 404

        payload = request.get_json(silent=True) or {}
        token = str(payload.get("participant_token") or request.headers.get("X-Moderator-Token") or "").strip()
        announce_falk = payload.get("announce_falk", True)

        role = ""
        if token and token == room.get("host_token"):
            role = "part_1"
        elif token and token == room.get("guest_token"):
            role = "part_2"
        else:
            return jsonify({"status": "error", "code": "UNAUTHORIZED_PARTICIPANT", "message": "Ogiltig deltagarnyckel."}), 403

        if room.get("moderation_paused") is True:
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 409

        now_ms = int(time.time() * 1000)
        existing_ov = room.get("overlap_event")
        if isinstance(existing_ov, dict) and (now_ms - int(existing_ov.get("ts") or 0)) < 3500:
            return jsonify({
                "status": "success",
                "overlap_event": existing_ov,
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 200

        operation_id = None

        if announce_falk:
            operation_id = _reserve_mod_room_ai(room, "overlap")

            if not operation_id:
                return jsonify({
                    "status": "error",
                    "code": "AI_OPERATION_BUSY",
                    "message": "FALK bearbetar redan samtalet.",
                }), 409

        overlap_event = _draw_room_overlap_winner(room)
        room["overlap_event"] = overlap_event
        room["active_turn_role"] = overlap_event["selected_role"]

        if not announce_falk:
            meta = room.get("moderator_meta") or _default_moderator_meta()
            meta["next_speaker"] = overlap_event["selected_speaker"]
            meta["overlap_event"] = overlap_event
            room["moderator_meta"] = meta
            _write_mod_room(code, room)

            return jsonify({
                "status": "success",
                "overlap_event": overlap_event,
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 200

        _write_mod_room(code, room)
        expected_revision = _mod_room_revision(room)

    try:
        if announce_falk:
            try:
                _run_moderator_room_falk_turn(
                    room,
                    is_checkin_synthesis=False,
                    final_compass=False,
                    current_role="",
                    overlap_event=overlap_event,
                )
            except Exception:
                return _mod_room_ai_failure_response(code, room)

        result = _complete_mod_room_ai(
            code,
            operation_id,
            expected_revision,
            room,
        )

        if result == "missing":
            return jsonify({
                "status": "error",
                "code": "ROOM_NOT_FOUND",
                "message": "Rummet hittades inte eller har löpt ut.",
            }), 404

        if result == "paused":
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
            }), 409

        if result != "committed":
            return jsonify({
                "status": "error",
                "code": "AI_OPERATION_CONFLICT",
                "message": "Samtalet har förändrats under FALK:s bearbetning.",
            }), 409

        return jsonify({
            "status": "success",
            "overlap_event": overlap_event,
            "room": _serialize_mod_room_public(room, viewer_role=role),
        }), 200

    finally:
        _release_mod_room_ai(code, operation_id)


@app.route("/api/moderator/room/<room_code>/message", methods=["POST"])
def post_moderator_room_message(room_code):
    code = _sanitize_room_code(room_code)
    with _mod_room_lock(code):
        room = _read_mod_room(code)
        if not room:
            return jsonify({"status": "error", "code": "ROOM_NOT_FOUND", "message": "Rummet hittades inte eller har löpt ut."}), 404

        payload = request.get_json(silent=True) or {}
        token = str(payload.get("participant_token") or request.headers.get("X-Moderator-Token") or "").strip()
        content = str(payload.get("content") or "").strip()[:3000]
        request_falk = payload.get("request_falk", True)
        final_compass = bool(payload.get("final_compass"))
        overlap_detected = bool(payload.get("overlap_detected"))

        role = ""
        if token and token == room.get("host_token"):
            role = "part_1"
        elif token and token == room.get("guest_token"):
            role = "part_2"
        else:
            return jsonify({"status": "error", "code": "UNAUTHORIZED_PARTICIPANT", "message": "Ogiltig deltagarnyckel."}), 403

        if room.get("moderation_paused") is True:
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen ar pausad av trygghetsskal.",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 409

        # Frivillig klientidentitet for bakatkompatibel idempotens.
        client_message_id = payload.get("client_message_id")

        if client_message_id is not None:
            if (
                not isinstance(client_message_id, str)
                or len(client_message_id) != 36
                or re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                    client_message_id,
                ) is None
            ):
                return jsonify({
                    "status": "error",
                    "code": "INVALID_CLIENT_MESSAGE_ID",
                    "message": "Ogiltig meddelandeidentitet.",
                }), 400

        # Sessionsbundet dubblettskydd under befintligt rumslas.
        receipt_key = None
        request_fingerprint = None

        if client_message_id is not None:
            import hashlib
            import json

            receipt_key = f"{role}:{client_message_id}"

            request_fingerprint = hashlib.sha256(
                json.dumps(
                    {
                        "content": content,
                        "request_falk": request_falk,
                        "final_compass": final_compass,
                        "overlap_detected": overlap_detected,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()

            receipts = room.get("_message_receipts") or {}
            existing_receipt = receipts.get(receipt_key)

            if existing_receipt is not None:
                if existing_receipt.get("fingerprint") != request_fingerprint:
                    return jsonify({
                        "status": "error",
                        "code": "MESSAGE_ID_CONFLICT",
                        "message": "Meddelandeidentiteten har redan anvants for ett annat underlag.",
                    }), 409

                return jsonify({
                    "status": "success",
                    "delivery_status": "received",
                    "client_message_id": client_message_id,
                    "duplicate": True,
                    "room": _serialize_mod_room_public(room, viewer_role=role),
                }), 200

            # Bevara samtliga kvittenser under rummets livstid.
            if len(receipts) >= 1000:
                return jsonify({
                    "status": "error",
                    "code": "MESSAGE_RECEIPT_LIMIT_REACHED",
                    "message": "Samtalsrummet har natt sin meddelandegrans.",
                }), 409

        if content:
            try:
                safety_decision = _assess_mod_room_safety(
                    content,
                    context_type=room.get("context") or "private",
                )
            except RuntimeError:
                return jsonify({
                    "status": "error",
                    "code": "SAFETY_ASSESSMENT_UNAVAILABLE",
                    "message": "Trygghetskontrollen är tillfälligt otillgänglig. Meddelandet har inte sparats.",
                }), 503

            if safety_decision["block_shared_moderation"]:
                _apply_mod_room_safety_pause(room)
                _write_mod_room(code, room)

                return jsonify({
                    "status": "error",
                    "code": "MODERATION_PAUSED",
                    "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
                    "room": _serialize_mod_room_public(room, viewer_role=role),
                }), 409

        now_ms = int(time.time() * 1000)
        msgs = room.get("messages") or []
        prev_msg = msgs[-1] if msgs else None
        rapid_collision = (
            isinstance(prev_msg, dict)
            and prev_msg.get("role") in {"part_1", "part_2"}
            and prev_msg.get("role") != role
            and (now_ms - int(prev_msg.get("ts") or 0)) <= 4500
        )

        if content:
            speaker_name = room.get("part_1_name", "Part 1") if role == "part_1" else room.get("part_2_name", "Part 2")
            room["messages"].append({
                "id": _mod_secrets.token_hex(6),
                "role": role,
                "speaker_name": speaker_name,
                "content": content,
                "ts": now_ms,
            })
            counts = room.setdefault("speaker_counts", {"part_1": 0, "part_2": 0})
            counts[role] = int(counts.get(role) or 0) + 1
            room["last_speaker_role"] = role

        active_overlap = None
        if overlap_detected or rapid_collision:
            existing_ov = room.get("overlap_event")
            if isinstance(existing_ov, dict) and (now_ms - int(existing_ov.get("ts") or 0)) < 3500:
                active_overlap = existing_ov
            else:
                active_overlap = _draw_room_overlap_winner(room)
            room["overlap_event"] = active_overlap
            room["active_turn_role"] = active_overlap["selected_role"]
        elif role in {"part_1", "part_2"}:
            room["overlap_event"] = None
            room["active_turn_role"] = _resolve_room_next_role(room, role)

        needs_ai = (
            request_falk
            or final_compass
            or active_overlap is not None
        )

        # Mottagning och samtalsandring sparas atomart tillsammans.
        if receipt_key is not None:
            room.setdefault("_message_receipts", {})[receipt_key] = {
                "fingerprint": request_fingerprint,
            }

        if not needs_ai:
            _write_mod_room(code, room)
            return jsonify({
                "status": "success",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 200

        operation_id = _reserve_mod_room_ai(room, "message")

        if not operation_id:
            _write_mod_room(code, room)
            return jsonify({
                "status": "error",
                "code": "AI_OPERATION_BUSY",
                "message": "Samtalet har uppdaterats. FALK bearbetar redan samtalet.",
                "room": _serialize_mod_room_public(room, viewer_role=role),
            }), 409

        _write_mod_room(code, room)
        expected_revision = _mod_room_revision(room)

    try:
        if request_falk or final_compass or active_overlap is not None:
            try:
                _run_moderator_room_falk_turn(
                    room,
                    is_checkin_synthesis=False,
                    final_compass=final_compass,
                    current_role=role,
                    overlap_event=active_overlap,
                )
            except Exception:
                return _mod_room_ai_failure_response(code, room)

        result = _complete_mod_room_ai(
            code,
            operation_id,
            expected_revision,
            room,
        )

        if result == "missing":
            return jsonify({
                "status": "error",
                "code": "ROOM_NOT_FOUND",
                "message": "Rummet hittades inte eller har löpt ut.",
            }), 404

        if result == "paused":
            return jsonify({
                "status": "error",
                "code": "MODERATION_PAUSED",
                "message": "Den gemensamma medlingen är pausad av trygghetsskäl.",
            }), 409

        if result != "committed":
            return jsonify({
                "status": "error",
                "code": "AI_OPERATION_CONFLICT",
                "message": "Samtalet har förändrats under FALK:s bearbetning.",
            }), 409

        return jsonify({
            "status": "success",
            "room": _serialize_mod_room_public(room, viewer_role=role),
        }), 200

    finally:
        _release_mod_room_ai(code, operation_id)


@app.route("/api/moderator/room/<room_code>", methods=["DELETE"])
def delete_moderator_room(room_code):
    code = _sanitize_room_code(room_code)
    with _mod_room_lock(code):
        room = _read_mod_room(code)
        if not room:
            # En misslyckad lasning bevisar inte att filen saknas.
            try:
                _mod_room_file(code).lstat()
            except FileNotFoundError:
                return jsonify({"status": "success", "deleted": True}), 200
            except OSError:
                pass

            return jsonify({
                "status": "error",
                "code": "ROOM_DELETION_UNVERIFIED",
                "deleted": False,
                "message": "Samtalsrummets radering kunde inte verifieras.",
            }), 503

        token = str(request.headers.get("X-Moderator-Token") or request.args.get("token") or "").strip()
        if not token or token not in {room.get("host_token"), room.get("guest_token")}:
            return jsonify({"status": "error", "message": "Behörighet saknas."}), 403

        if not _delete_mod_room(code):
            return jsonify({
                "status": "error",
                "code": "ROOM_DELETION_UNVERIFIED",
                "deleted": False,
                "message": "Samtalsrummets radering kunde inte verifieras.",
            }), 503

        return jsonify({"status": "success", "deleted": True}), 200
# === END FALK_MODERATOR_ROOMS_AND_META ===




# === FALK LIVE VOICE SESSION ADAPTER ===

def _verify_voice_eligibility(auth_uid: str) -> bool:
    """
    Återanvänder befintliga kontogodkännanden för Live Voice.
    Ingen separat bekräftelse eller registrering krävs.
    """
    if not supabase or not auth_uid:
        return False

    try:
        result = (
            supabase.table("user_profiles")
            .select(
                "is_adult_confirmed,"
                "terms_accepted_at,"
                "privacy_accepted_at"
            )
            .eq("id", auth_uid)
            .limit(1)
            .execute()
        )
        rows = result.data or []

        if len(rows) == 1:
            profile = rows[0]
            adult_ok = profile.get("is_adult_confirmed") is True
            terms_ok = bool(
                str(profile.get("terms_accepted_at") or "").strip()
            )
            privacy_ok = bool(
                str(profile.get("privacy_accepted_at") or "").strip()
            )

            if adult_ok and terms_ok and privacy_ok:
                return True

    except Exception as e:
        logging.warning(
            f"Voice-profil kunde inte verifieras: {type(e).__name__}"
        )

    if SUPABASE_SERVICE_ROLE_KEY:
        try:
            user_resp = supabase.auth.admin.get_user_by_id(auth_uid)
            user_obj = getattr(user_resp, "user", None)
            meta = getattr(user_obj, "user_metadata", None) or {}

            adult_ok = (
                meta.get("is_adult_confirmed") is True
                or meta.get("age_verified_18_plus") is True
            )
            terms_ok = (
                meta.get("terms_accepted") is True
                or bool(str(meta.get("terms_accepted_at") or "").strip())
            )
            privacy_ok = bool(
                str(meta.get("privacy_accepted_at") or "").strip()
            )

            return adult_ok and terms_ok and privacy_ok

        except Exception as e:
            logging.warning(
                f"Voice-metadata kunde inte verifieras: {type(e).__name__}"
            )

    return False


@app.route("/api/voice/session", methods=["POST", "OPTIONS"])
def create_voice_session():
    if request.method == "OPTIONS":
        return "", 200

    auth_uid, _email, is_premium = _resolve_auth_user()

    if not auth_uid:
        return jsonify({
            "status": "error",
            "code": "AUTH_REQUIRED",
            "message": "Inloggning krävs för FALK Live Voice.",
        }), 401

    if not is_premium:
        return jsonify({
            "status": "error",
            "code": "PREMIUM_REQUIRED",
            "message": "FALK Live Voice kräver Premium eller aktiv B2B-licens.",
        }), 403


    if not OPENAI_API_KEY:
        return jsonify({
            "status": "error",
            "code": "VOICE_NOT_CONFIGURED",
            "message": "Live Voice är inte konfigurerat på servern.",
        }), 503

    try:
        data = request.get_json(silent=True) or {}
        from realtime_audio import LIVE_VOICE_MODEL, normalize_voice

        realtime_voice = normalize_voice(data.get("voice"))

        focus_sliders = _normalize_focus_sliders(
            data.get("focus")
        )

        memories, compass_summary = _fetch_user_continuity(auth_uid)

        loop_items, derived_compass = (
            _build_active_compass_goal_loop(
                auth_uid,
                focus_sliders
            )
        )

        if loop_items:
            memories.extend(loop_items)

        if not compass_summary and derived_compass:
            compass_summary = derived_compass

        system_prompt = build_falk_system_prompt(
            user_message="",
            current_stage="TRYGGHET",
            is_guest=False,
            focus_sliders=focus_sliders,
            user_context_memories=memories,
            compass_summary=compass_summary,
            response_variant="default",
            user_id=auth_uid,
            is_new_session=True,
        )

        system_prompt += (
            "\n\n[FALK LIVE VOICE]\n"
            "Du befinner dig i ett naturligt röstsamtal med användaren. "
            "Behåll FALKs identitet, värderingar, samtalsfaser och "
            "trygghetsprinciper. "
            "Tala naturlig, varm och tydlig svenska. "
            "Använd kortare muntliga formuleringar än i skrift. "
            "Bygg vidare på verifierad användarkontext utan att "
            "upprepa redan kända frågor. "
            "Respektera användarens autonomi och integritet. "
            "Hitta aldrig på tidigare samtal eller minnen."
            "\n\n[FALK LIVE VOICE - AVSLUTSPROTOKOLL]\n"
            "Identifiera naturligt när användaren vill avsluta den aktuella "
            "livesessionen, exempelvis genom hej då eller tack för idag. "
            "Skilj detta från samtal om att avsluta något annat. "
            "Vid avslutsavsikt, anropa falk_session_end med action=request. "
            "Invänta funktionens resultat innan du ställer avslutsfrågan. "
            "Fråga sedan: Vill du att jag avslutar vår livesession? "
            "Invänta ett nytt uttryckligt svar från användaren. "
            "Vid ett tydligt ja på just denna fråga, anropa funktionen "
            "med action=confirm. "
            "Vid nej, ändrad avsikt eller nytt samtalsämne, anropa "
            "funktionen med action=cancel och fortsätt samtalet. "
            "Vid otydligt svar, be om förtydligande. "
            "Tystnad är aldrig ett godkännande. "
            "Bekräfta aldrig avslut på användarens vägnar. "
            "Efter godkänt confirm-resultat, säg en kort varm avskedsfras "
            "utan följdfrågor. "
            "Om funktionen avvisar avslutet ska sessionen fortsätta. "
        )

        import openai

        client = openai.OpenAI(
            api_key=OPENAI_API_KEY,
            timeout=25.0,
        )

        secret = client.realtime.client_secrets.create(
            expires_after={
                "anchor": "created_at",
                "seconds": 600,
            },
            session={
                "type": "realtime",
                "model": LIVE_VOICE_MODEL,
                "instructions": system_prompt,
                "output_modalities": ["audio"],
                "tools": [
                    {
                        "type": "function",
                        "name": "falk_session_end",
                        "description": (
                            "Hantera avslutsavsikt, uttrycklig "
                            "bekräftelse eller återkallat avslut "
                            "av aktuell livesession."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": [
                                        "request",
                                        "confirm",
                                        "cancel"
                                    ]
                                }
                            },
                            "required": ["action"],
                            "additionalProperties": False
                        }
                    }
                ],
                "tool_choice": "auto",
                "max_output_tokens": 800,
                "audio": {
                    "input": {
                        "format": {
                            "type": "audio/pcm",
                            "rate": 24000,
                        },
                        "noise_reduction": {
                            "type": "far_field",
                        },
                        "transcription": {
                            "model": "whisper-1",
                            "language": "sv",
                        },
                        "turn_detection": {
                            "type": "server_vad",
                            "create_response": True,
                            "interrupt_response": True,
                        },
                    },
                    "output": {
                        "format": {
                            "type": "audio/pcm",
                            "rate": 24000,
                        },
                        "voice": realtime_voice,
                    },
                },
            },
            timeout=20.0,
        )

        ephemeral_key = getattr(secret, "value", None)

        if not ephemeral_key:
            logging.error(
                "GA Realtime-session saknar client_secret."
            )
            return jsonify({
                "status": "error",
                "code": "VOICE_SESSION_INVALID",
                "message": "Kunde inte skapa en giltig röstsessionsnyckel.",
            }), 502

        return jsonify({
            "status": "success",
            "client_secret": ephemeral_key,
            "expires_at": getattr(secret, "expires_at", None),
            "model": LIVE_VOICE_MODEL,
        }), 200

    except Exception as e:
        logging.error(
            f"FALK GA Realtime-session misslyckades: {type(e).__name__}"
        )
        return jsonify({
            "status": "error",
            "code": "VOICE_SESSION_FAILED",
            "message": "Kunde inte starta röstsamtalet just nu.",
        }), 502


# === END FALK LIVE VOICE SESSION ADAPTER ===


# === FALK PREMIUM TTS (OPENAI AUDIO SPEECH) ===
from realtime_audio import (
    ALLOWED_VOICES as ALLOWED_TTS_VOICES,
    generate_read_aloud,
    normalize_voice,
    normalize_speed,
)


@app.route("/api/tts", methods=["POST"])
def generate_tts_audio():
    """
    Genererar röstljud (WAV) via OpenAI Realtime för autentiserade Premium- och B2B-användare.
    Ingen ljuddata eller text lagras i databas (GDPR-kompatibel direktström).
    """
    uid, _email, is_premium = _resolve_auth_user()
    if not uid:
        return jsonify({"error": "Inloggning krävs för AI-röst."}), 401
    if not is_premium:
        return jsonify({"error": "AI-röst och röstval kräver Premium eller aktiv B2B-licens."}), 403

    if not OPENAI_API_KEY:
        return jsonify({"error": "Röstsyntes är inte konfigurerad på servern."}), 503

    data = request.get_json(silent=True) or {}
    raw_text = str(data.get("text") or "").strip()
    clean_text = re.sub(r"[#*`_~>]+", "", raw_text)
    clean_text = " ".join(clean_text.split())

    if not clean_text:
        return jsonify({"error": "Ingen text att läsa upp."}), 400

    # Hårt teckentak per anrop för kostnads- och latensskydd
    clean_text = clean_text[:1500]

    voice = normalize_voice(data.get("voice"))
    speed = normalize_speed(data.get("speed", 0.98))

    try:
        audio_bytes = generate_read_aloud(
            api_key=OPENAI_API_KEY,
            text=clean_text,
            voice=voice,
            speed=speed,
        )

        return Response(
            audio_bytes,
            status=200,
            mimetype="audio/wav",
            headers={"Cache-Control": "no-store"},
        )
    except Exception as e:
        logging.error(f"TTS-generering misslyckades för uid={uid}: {type(e).__name__}")
        return jsonify({"error": "Kunde inte generera röstljud just nu."}), 502
# === END FALK PREMIUM TTS ===


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port, debug=False)


_CHAT_TURN_METRICS = {
    "turns_total": 0,
    "fast_path_turns": 0,
    "llm_gate_turns": 0,
    "total_duration_ms": 0.0,
}


def record_chat_turn_telemetry(duration_ms: float, gate_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = gate_meta or {}
    is_fast = meta.get("skipped") == "deterministic_clean_pass"
    _CHAT_TURN_METRICS["turns_total"] += 1
    if is_fast:
        _CHAT_TURN_METRICS["fast_path_turns"] += 1
    else:
        _CHAT_TURN_METRICS["llm_gate_turns"] += 1
    safe_ms = max(0.0, float(duration_ms or 0.0))
    _CHAT_TURN_METRICS["total_duration_ms"] += safe_ms
    avg_ms = round(_CHAT_TURN_METRICS["total_duration_ms"] / max(1, _CHAT_TURN_METRICS["turns_total"]), 1)
    path_label = "deterministic_clean_pass" if is_fast else (meta.get("skipped") or "llm_gate")
    logging.info(
        f"CHAT_TURN_METRIC path={path_label} duration_ms={round(safe_ms, 1)} "
        f"turns_total={_CHAT_TURN_METRICS['turns_total']} fast_path_turns={_CHAT_TURN_METRICS['fast_path_turns']} avg_ms={avg_ms}"
    )
    return dict(_CHAT_TURN_METRICS, avg_duration_ms=avg_ms)
