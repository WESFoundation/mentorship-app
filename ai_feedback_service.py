"""
Cloud Voice Feedback Structuring Service & Queue
Supports Groq Whisper Turbo, Azure OpenAI, Anthropic, and OpenAI fallback.
Runs a background sequential FIFO queue worker to keep Flask server memory ultra-low (<40MB).
"""

import os
import time
import json
import uuid
import queue
import logging
import threading
import urllib.request
import urllib.error

try:
    import requests
except ImportError:
    requests = None

logger = logging.getLogger(__name__)

# Keys from environment (Coolify / .env)
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_STT_API_KEY = os.environ.get("GROQ_STT_API_KEY", "").strip()
AZURE_OPENAI_API_KEY = (
    os.environ.get("AZURE_OPENAI_API_KEY", "").strip()
    or os.environ.get("AZURE_AI_FOUNDRY_API_KEY", "").strip()
)
AZURE_OPENAI_ENDPOINT = (
    os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
    or os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT", "").strip()
)
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
TRANSCRIBE_API_KEY = os.environ.get("TRANSCRIBE_API_KEY", "").strip()

# Default models
GROQ_STT_MODEL = os.environ.get("GROQ_STT_MODEL", "whisper-large-v3-turbo")
GROQ_LLM_MODEL = os.environ.get("GROQ_LLM_MODEL", "qwen/qwen3.8-27b")
AZURE_OPENAI_DEPLOYMENT = (
    os.environ.get("AZURE_OPENAI_DEPLOYMENT", "").strip()
    or os.environ.get("AZURE_AI_FOUNDRY_MODEL", "").strip()
    or "model-router"
)

# Task queue and thread-safe store
task_queue = queue.Queue()
task_results = {}
task_results_lock = threading.Lock()


def get_groq_api_key():
    return os.environ.get("GROQ_API_KEY", "").strip() or GROQ_API_KEY


def get_groq_stt_api_key():
    """Returns Groq API key dedicated to Whisper STT transcription only."""
    return (
        os.environ.get("GROQ_STT_API_KEY", "").strip()
        or GROQ_STT_API_KEY
        or get_groq_api_key()
    )


def get_azure_config():
    """Returns (api_key, endpoint, deployment) dynamically from environment."""
    key = (
        os.environ.get("AZURE_OPENAI_API_KEY", "").strip()
        or os.environ.get("AZURE_AI_FOUNDRY_API_KEY", "").strip()
        or AZURE_OPENAI_API_KEY
    )
    endpoint = (
        os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
        or os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT", "").strip()
        or AZURE_OPENAI_ENDPOINT
    )
    deployment = (
        os.environ.get("AZURE_OPENAI_DEPLOYMENT", "").strip()
        or os.environ.get("AZURE_AI_FOUNDRY_MODEL", "").strip()
        or AZURE_OPENAI_DEPLOYMENT
        or "model-router"
    )
    return key, endpoint, deployment


def is_ai_configured():
    azure_key, azure_endpoint, _ = get_azure_config()
    return bool(get_groq_stt_api_key() or get_groq_api_key() or (azure_key and azure_endpoint) or ANTHROPIC_API_KEY or TRANSCRIBE_API_KEY)


def transcribe_audio_cloud(audio_bytes: bytes, filename: str = "feedback.webm", mimetype: str = "audio/webm") -> str:
    """Sends audio to Groq Whisper Turbo (or OpenAI/Azure fallback) for fast transcription."""
    groq_key = get_groq_stt_api_key()
    if groq_key:
        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex[:16]}"
        body = bytearray()
        
        # model field
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
        body.extend(f"{GROQ_STT_MODEL}\r\n".encode())
        
        # response format
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="response_format"\r\n\r\n')
        body.extend(b"json\r\n")

        # file field
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
        body.extend(f"Content-Type: {mimetype or 'audio/webm'}\r\n\r\n".encode())
        body.extend(audio_bytes)
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            data=bytes(body),
            headers={
                "Authorization": f"Bearer {groq_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "WES-Mentorship-CloudAudio/1.0"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode())
                text = (data.get("text") or "").strip()
                if not text:
                    raise ValueError("No speech detected in audio")
                return text
        except urllib.error.HTTPError as err:
            err_msg = err.read().decode(errors="ignore")
            logger.error(f"Groq Whisper HTTP error {err.code}: {err_msg}")
            raise RuntimeError(f"Groq transcription error ({err.code}): {err_msg[:200]}")
        except Exception as e:
            logger.error(f"Groq Whisper network error: {e}")
            raise

    # 2. Try Azure OpenAI Whisper if deployed on resource
    azure_key, azure_endpoint, _ = get_azure_config()
    if azure_key and azure_endpoint:
        whisper_dep = os.environ.get("AZURE_WHISPER_DEPLOYMENT", "whisper").strip()
        ep_clean = azure_endpoint.rstrip("/")
        base_host = ep_clean.split("/openai")[0] if "/openai" in ep_clean else ep_clean
        whisper_url = f"{base_host}/openai/deployments/{whisper_dep}/audio/transcriptions?api-version=2024-02-15-preview"
        
        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex[:16]}"
        body = bytearray()
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="file"; filename="recording.webm"\r\n')
        body.extend(f"Content-Type: {mimetype or 'audio/webm'}\r\n\r\n".encode())
        body.extend(audio_bytes)
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            whisper_url,
            data=bytes(body),
            headers={
                "api-key": azure_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "WES-Mentorship-CloudAudio/1.0"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode())
                text = (data.get("text") or "").strip()
                if text:
                    return text
        except Exception as e:
            logger.info(f"Azure OpenAI Whisper STT attempt ({whisper_dep}): {e}")

    # 3. Fallback to Azure Cognitive Services Speech STT if Azure key is available
    if azure_key:
        region = os.environ.get("AZURE_SPEECH_REGION", "southindia").strip()
        stt_url = f"https://{region}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1?language=en-US"
        m = (mimetype or "").lower()
        if "webm" in m:
            ct = "audio/webm; codecs=opus"
        elif "ogg" in m:
            ct = "audio/ogg; codecs=opus"
        elif "wav" in m:
            ct = "audio/wav; codecs=audio/pcm; samplerate=16000"
        else:
            ct = "audio/webm; codecs=opus"

        req = urllib.request.Request(
            stt_url,
            data=audio_bytes,
            headers={
                "Ocp-Apim-Subscription-Key": azure_key,
                "Content-Type": ct,
                "Accept": "application/json",
                "User-Agent": "WES-Mentorship-CloudAudio/1.0"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode())
                text = (data.get("DisplayText") or data.get("Text") or "").strip()
                if text:
                    return text
        except urllib.error.HTTPError as err:
            err_msg = err.read().decode(errors="ignore")
            logger.warning(f"Azure Speech STT HTTP error {err.code}: {err_msg}")
        except Exception as e:
            logger.warning(f"Azure Speech STT network error: {e}")

    # 4. Fallback to legacy transcribe_audio if configured
    transcribe_key = os.environ.get("TRANSCRIBE_API_KEY")
    if transcribe_key:
        base = (os.environ.get("TRANSCRIBE_API_BASE") or "https://api.openai.com/v1").rstrip("/")
        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex[:16]}"
        body = bytearray()
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
        body.extend(f"{os.environ.get('TRANSCRIBE_MODEL', 'whisper-1')}\r\n".encode())
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
        body.extend(f"Content-Type: {mimetype or 'audio/webm'}\r\n\r\n".encode())
        body.extend(audio_bytes)
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            f"{base}/audio/transcriptions",
            data=bytes(body),
            headers={
                "Authorization": f"Bearer {transcribe_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "WES-Mentorship-CloudAudio/1.0"
            }
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode())
            text = (data.get("text") or "").strip()
            if not text:
                raise ValueError("No speech detected in audio")
            return text

    raise ValueError("Speech-to-text not available. Add GROQ_API_KEY (free at console.groq.com) or deploy 'whisper' model in Microsoft Foundry.")


def _parse_llm_json(raw_content: str) -> dict:
    """Safely extracts a JSON object from LLM output, stripping think tags and markdown fences."""
    if not raw_content or not str(raw_content).strip():
        raise ValueError("LLM returned empty response")
    text = str(raw_content).strip()
    # Strip <think>...</think> blocks if present
    import re
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    # Strip markdown code fences
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Extract outermost {...} object
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start:end + 1]
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("LLM response did not contain valid JSON object")


def _fallback_structure_transcript(transcript: str, schema: dict) -> dict:
    """Deterministic fallback splitter if cloud LLM structuring returns empty/invalid output."""
    import re
    clean = (transcript or "").strip()
    fields = list(schema["fields"].keys())
    result = {k: (None if k in ("rating", "mentor_rating") else "") for k in fields}

    lower = clean.lower()
    if "rating" in result:
        m_rate = re.search(r"\b(?:my\s+(?:work|task)|satisfaction|rate\s+(?:this|task)|rating(?:\s+is)?)\D{0,15}([1-5])(?:\s*/\s*5|\s+out\s+of\s+5|\s+stars?)?\b", lower)
        if m_rate:
            result["rating"] = int(m_rate.group(1))
    if "mentor_rating" in result:
        m_mrate = re.search(r"\bmentor(?:\s+(?:support|helpfulness|rating))?\D{0,15}([1-5])(?:\s*/\s*5|\s+out\s+of\s+5|\s+stars?)?\b", lower)
        if m_mrate:
            result["mentor_rating"] = int(m_mrate.group(1))

    # Try splitting by common spoken section cues
    if "challenges" in result and "nextSteps" in result:
        m_chal = re.search(r"\b(challenges?\s+faced|difficulties|challenges?)\b", lower)
        m_next = re.search(r"\b(next\s+steps?|moving\s+forward)\b", lower)
        m_extra = re.search(r"\b(additional\s+notes?|extra\s+notes?|anything\s+else)\b", lower)
        cuts = []
        if m_chal:
            cuts.append((m_chal.start(), "challenges"))
        if m_next:
            cuts.append((m_next.start(), "nextSteps"))
        if m_extra:
            cuts.append((m_extra.start(), "extra"))
        cuts.sort(key=lambda x: x[0])
        if cuts:
            primary_key = "text" if "text" in result else fields[0]
            result[primary_key] = clean[:cuts[0][0]].strip()
            for idx, (pos, key) in enumerate(cuts):
                end_pos = cuts[idx + 1][0] if idx + 1 < len(cuts) else len(clean)
                result[key] = clean[pos:end_pos].strip()
            return result

    primary_key = "text" if "text" in result else ("feedback" if "feedback" in result else fields[0])
    result[primary_key] = clean
    return result


def _clean_structured_fields(res_json: dict, schema: dict) -> dict:
    cleaned = {}
    for k in schema["fields"].keys():
        val = res_json.get(k)
        if k in ("rating", "mentor_rating"):
            try:
                num = int(round(float(val))) if val is not None and str(val).strip() != "" else None
                cleaned[k] = num if (num is not None and 1 <= num <= 5) else None
            except (ValueError, TypeError):
                cleaned[k] = None
        elif isinstance(val, list):
            cleaned[k] = " ".join(str(i) for i in val if str(i).strip())
        elif val is not None:
            cleaned[k] = str(val).strip()
        else:
            cleaned[k] = ""
    return cleaned


def structure_feedback_cloud(transcript: str, form_type: str = "generic", task_title: str = "", task_description: str = "") -> dict:
    """
    Structures the transcript into form fields using Microsoft Foundry (Azure OpenAI) primarily,
    with Groq Qwen/Llama and Anthropic fallback.
    Handles: mentee_reflection, mentor_reflection, mentor_rating, institution_reflection, generic.
    """
    groq_key = get_groq_api_key()
    azure_key, azure_endpoint, azure_deployment = get_azure_config()

    # Form schemas and field specifications
    form_schemas = {
        "mentee_reflection": {
            "fields": {
                "rating": "Integer 1 to 5 for how satisfied the mentee is with their own work on this task (null if no rating or score is mentioned)",
                "mentor_rating": "Integer 1 to 5 for how helpful the mentor was on this task (null if mentor rating/helpfulness score is not mentioned)",
                "text": "Detailed descriptive sentences on what was learned and what went well",
                "challenges": "Detailed descriptive sentences on difficulties or challenges faced",
                "nextSteps": "Actionable next steps or recommendations",
                "extra": "Any additional thoughts or context"
            },
            "desc": "mentee self-reflection and ratings on a mentoring task"
        },
        "mentor_reflection": {
            "fields": {
                "text": "Detailed descriptive sentences on how the session/task went and key discussion points",
                "extra": "Additional notes, recommendations, or observations"
            },
            "desc": "mentor reflection on a mentoring session"
        },
        "mentor_rating": {
            "fields": {
                "rating": "Integer rating between 1 and 5 for the task review (null if not mentioned)",
                "feedback": "Overall evaluation of task completion and mentee progress",
                "strengths": "Observed strengths, accomplishments, and areas for improvement"
            },
            "desc": "mentor task review and rating"
        },
        "institution_reflection": {
            "fields": {
                "text": "Evaluation of mentee progress or session outcomes",
                "notes": "Internal administrative notes or follow-up items"
            },
            "desc": "institution coordinator task evaluation"
        },
        "generic": {
            "fields": {
                "rating": "Integer rating from 1 to 5 (null if not mentioned)",
                "summary": "Short title, strictly 2-4 words max",
                "challenges_faced": "Detailed descriptive sentences explaining bottlenecks, issues, or difficulties",
                "what_went_well": "Detailed descriptive sentences highlighting accomplishments and progress",
                "areas_for_improvement": "Detailed descriptive sentences outlining recommendations and next steps"
            },
            "desc": "structured mentorship task feedback"
        }
    }

    schema = form_schemas.get(form_type, form_schemas["generic"])
    field_prompt = "\n".join([f'- "{k}": {v}' for k, v in schema["fields"].items()])

    context_lines = []
    if task_title and task_title.strip():
        context_lines.append(f"Task Title: {task_title.strip()}")
    if task_description and task_description.strip():
        context_lines.append(f"Task Description: {task_description.strip()}")
    context_block = ("\n" + "\n".join(context_lines) + "\n") if context_lines else ""

    system_msg = (
        f"You are a concise JSON generator for a mentorship platform. Your role is structuring {schema['desc']}. "
        "Output valid JSON only. Do not wrap in markdown or backticks. Keep 'summary' (if present) strictly 2-4 words, "
        "and make all descriptive fields full, clear, grammatically tidy sentences. "
        "Whenever the speaker states or implies ratings, stars, or scores out of 5 for their own work/task or for mentor helpfulness/support "
        "(for example '4 out of 5', '5 stars for my mentor', 'satisfaction 3', 'rate task 4'), ALWAYS extract the exact integer (1-5) into "
        "'rating' (task/self satisfaction) and 'mentor_rating' (mentor helpfulness) as defined in the requested keys; return null only if not mentioned. "
        "Preserve the speaker's true intent without fabricating facts."
    )

    user_prompt = f"""{context_block}Spoken Feedback Transcript: "{transcript[:12000]}"

Extract and format into valid JSON with these keys:
{field_prompt}"""

    # 1. Primary: Microsoft Foundry / Azure OpenAI (paid Foundry keys take priority when configured)
    if azure_key and azure_endpoint:
        ep = azure_endpoint.rstrip("/")
        if "/chat/completions" in ep:
            url = ep
        elif "/openai/v1" in ep:
            url = f"{ep}/chat/completions"
        elif "services.ai.azure.com" in ep:
            url = f"{ep}/openai/v1/chat/completions"
        else:
            url = f"{ep}/openai/deployments/{azure_deployment}/chat/completions?api-version=2024-02-15-preview"

        payload = {
            "model": azure_deployment,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_prompt}
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            "max_tokens": 2000
        }
        headers = {
            "api-key": azure_key,
            "Authorization": f"Bearer {azure_key}",
            "Content-Type": "application/json",
            "User-Agent": "WES-Mentorship-CloudAudio/1.0"
        }

        res_json = None
        last_err = None
        for attempt_payload in (
            payload,
            {k: v for k, v in payload.items() if k != "response_format"},
        ):
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(attempt_payload).encode("utf-8"),
                    headers=headers,
                )
                with urllib.request.urlopen(req, timeout=45) as resp:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    data = _parse_llm_json(raw_body)
                    choices = data.get("choices") or []
                    content = (choices[0].get("message") or {}).get("content") if choices else ""
                    res_json = _parse_llm_json(content or "")
                    tokens = data.get("usage", {})
                    cleaned = _clean_structured_fields(res_json, schema)
                    cleaned["_tokens"] = tokens
                    return cleaned
            except Exception as exc:
                last_err = exc
                logger.warning(f"Azure structuring attempt failed: {exc}")

        if not groq_key:
            logger.error(f"Azure structuring exhausted retries ({last_err}); using transcript splitter fallback.")
            return _fallback_structure_transcript(transcript, schema)

    # 2. Fallback: Groq Qwen / Llama
    if groq_key:
        payload = {
            "model": GROQ_LLM_MODEL,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_prompt}
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            "max_tokens": 2000
        }

        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {groq_key}",
                "Content-Type": "application/json",
                "User-Agent": "WES-Mentorship-CloudAudio/1.0"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                content = data["choices"][0]["message"].get("content") or ""
                tokens = data.get("usage", {})
                res_json = _parse_llm_json(content)
        except urllib.error.HTTPError as err:
            err_msg = err.read().decode(errors="ignore")
            if err.code == 404 or "model" in err_msg.lower():
                payload["model"] = "llama-3.3-70b-versatile"
                req2 = urllib.request.Request(
                    "https://api.groq.com/openai/v1/chat/completions",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {groq_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "WES-Mentorship-CloudAudio/1.0"
                    }
                )
                with urllib.request.urlopen(req2, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    content = data["choices"][0]["message"].get("content") or ""
                    tokens = data.get("usage", {})
                    res_json = _parse_llm_json(content)
            else:
                logger.error(f"Groq Chat HTTP error {err.code}: {err_msg}")
                raise RuntimeError(f"Groq structuring error ({err.code}): {err_msg[:200]}")

        cleaned = _clean_structured_fields(res_json, schema)
        cleaned["_tokens"] = tokens
        return cleaned

    # 3. Fallback to legacy Claude in ai_service.py if available
    if ANTHROPIC_API_KEY:
        import ai_service
        return ai_service.structure_feedback(transcript, form_type)

    raise ValueError("No LLM API key (AZURE_OPENAI_API_KEY, GROQ_API_KEY, or ANTHROPIC_API_KEY) configured.")


def queue_worker():
    """Background worker processing audio requests sequentially without blocking web server."""
    while True:
        task = task_queue.get()
        if task is None:
            break
        task_id = task["task_id"]
        audio_bytes = task.get("audio_bytes")
        filename = task.get("filename", "feedback.webm")
        mimetype = task.get("mimetype", "audio/webm")
        transcript = task.get("transcript", "")
        form_type = task.get("form_type", "generic")
        mode = task.get("mode", "transcribe_and_structure")
        task_title = task.get("task_title", "")
        task_description = task.get("task_description", "")
        t0 = task["start_time"]

        try:
            stt_latency_ms = 0.0
            if audio_bytes and not transcript:
                with task_results_lock:
                    task_results[task_id] = {"status": "transcribing", "queue_position": 0}
                stt_t0 = time.perf_counter()
                transcript = transcribe_audio_cloud(audio_bytes, filename=filename, mimetype=mimetype)
                stt_latency_ms = round((time.perf_counter() - stt_t0) * 1000, 1)

            if not transcript:
                raise ValueError("No speech detected in audio")

            # If mode is transcribe_only, stop here and let user preview & edit before structuring
            if mode == "transcribe_only":
                with task_results_lock:
                    task_results[task_id] = {
                        "status": "transcribed",
                        "success": True,
                        "transcript": transcript,
                        "fields": {},
                        "benchmark": {
                            "total_latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                            "stt_latency_ms": stt_latency_ms
                        }
                    }
                continue

            with task_results_lock:
                task_results[task_id] = {
                    "status": "structuring",
                    "transcript": transcript,
                    "queue_position": 0
                }

            infer_t0 = time.perf_counter()
            feedback_data = structure_feedback_cloud(
                transcript,
                form_type=form_type,
                task_title=task_title,
                task_description=task_description
            )
            tokens_info = feedback_data.pop("_tokens", {})
            infer_latency_ms = round((time.perf_counter() - infer_t0) * 1000, 1)

            with task_results_lock:
                task_results[task_id] = {
                    "status": "completed",
                    "success": True,
                    "transcript": transcript,
                    "fields": feedback_data,
                    "tokens_used": tokens_info,
                    "benchmark": {
                        "total_latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "stt_latency_ms": stt_latency_ms,
                        "inference_latency_ms": infer_latency_ms
                    }
                }
        except Exception as e:
            logger.exception(f"Error processing task {task_id}: {e}")
            with task_results_lock:
                task_results[task_id] = {
                    "status": "failed",
                    "success": False,
                    "error": str(e),
                    "transcript": transcript
                }
        finally:
            task_queue.task_done()
            _cleanup_old_tasks()


def _cleanup_old_tasks():
    """Keeps results cache bounded; clears items if exceeding 500 tasks."""
    with task_results_lock:
        if len(task_results) > 500:
            keys = list(task_results.keys())[:100]
            for k in keys:
                task_results.pop(k, None)


# Start background daemon worker thread immediately
_worker_thread = threading.Thread(target=queue_worker, daemon=True, name="CloudAudioQueueWorker")
_worker_thread.start()


def enqueue_task(audio_bytes=None, filename="feedback.webm", mimetype="audio/webm",
                 transcript="", form_type="generic", mode="transcribe_and_structure",
                 task_title="", task_description="") -> str:
    """Enqueues audio or transcript task and returns task_id."""
    task_id = str(uuid.uuid4())
    pos = task_queue.qsize() + 1
    with task_results_lock:
        task_results[task_id] = {
            "status": "queued",
            "queue_position": pos
        }

    task_queue.put({
        "task_id": task_id,
        "audio_bytes": audio_bytes,
        "filename": filename,
        "mimetype": mimetype,
        "transcript": transcript,
        "form_type": form_type,
        "mode": mode,
        "task_title": task_title,
        "task_description": task_description,
        "start_time": time.perf_counter()
    })
    return task_id


def get_task_result(task_id: str) -> dict:
    """Retrieves current status or finished result for a task."""
    with task_results_lock:
        res = task_results.get(task_id)
        if not res:
            return None
        res_copy = dict(res)
        if res_copy.get("status") == "queued":
            res_copy["queue_position"] = max(1, task_queue.qsize())
        return res_copy
