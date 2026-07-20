"""
Meeting Copilot — Phase 3 Backend Orchestration

This service wires together the Phase 1 (audio + transcription) and Phase 2 (RAG + LLM)
components into a single FastAPI process that exposes a WebSocket endpoint at
ws://127.0.0.1:8765/overlay for the Electron overlay.

Architecture:
┌─────────────┐    AudioManager (daemon threads)    ┌──────────────────┐
│ Microphone  │ ───► VAD + resample ────────────────►│ WhisperTranscriber │
└─────────────┘                                    └────────┬─────────┘
                                                             │ on_transcript callback (sync)
                                                             ▼
                    ┌─────────────────────────────────────────────────────┐
                    │  Rolling transcript buffer + question detection      │
                    │  When question detected:                            │
                    │    1. Retrieve relevant chunks (Retriever)          │
                    │    2. Build grounded prompt                         │
                    │    3. LLMClient.stream_answer_callback()           │
                    │       - each token → suggestion-token WS message   │
                    │       - final answer → suggestion-done WS message  │
                    └─────────────────────────────────────────────────────┘
"""
import utils.clients
import utils.http_session
import utils.transport
import utils.session
import asyncio
import json
import os
import re
import sys
import threading
from pathlib import Path
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

# Load environment variables from .env file
from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.websockets import WebSocketState
import uvicorn

# ============================================================================
# Import existing components (Phase 1 + Phase 2)
# ============================================================================
from backend.audio.capture import AudioManager
from backend.audio.transcription import WhisperTranscriber
from backend.rag.retrieval import Retriever
from backend.rag.llm import LLMClient, GROUNDING_TEMPLATE
from backend.rag.ingestion import DocumentIngester, IngestionResult

# ============================================================================
# Thread-safe message queue (sync → async bridge)
# ============================================================================
class ThreadSafeQueue:
    """Lock-free queue for sync callbacks to push messages into async loop."""
    def __init__(self):
        self._queue: deque = deque()
        self._lock: asyncio.Lock = None  # Will be set in async context

    def push(self, msg: Dict[str, Any]) -> None:
        self._queue.append(msg)

    async def drain(self) -> List[Dict[str, Any]]:
        """Atomically drain the queue and return all pending messages."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            msgs = list(self._queue)
            self._queue.clear()
            return msgs


message_queue = ThreadSafeQueue()


def enqueue_message(msg: Dict[str, Any]) -> None:
    """Synchronous callers use this to push messages into the async loop."""
    message_queue.push(msg)


# ============================================================================
# WebSocket connection manager
# ============================================================================
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: Dict[str, Any]):
        """Send a message to all connected clients, removing dead ones."""
        data = json.dumps(message)
        dead = []
        for ws in self.active_connections:
            try:
                if ws.client_state == WebSocketState.CONNECTED:
                    await ws.send_text(data)
            except Exception:
                dead.append(ws)
        # Remove dead connections
        for d in dead:
            self.disconnect(d)
        return data

    async def send(self, websocket: WebSocket, message: Dict[str, Any]):
        await websocket.send_text(json.dumps(message))


manager = ConnectionManager()


# ============================================================================
# Question detection (Rule-based v1 — swappable module per CLIENT_BRIEF)
# ============================================================================
class QuestionDetector:
    """
    Detects presenter-directed questions in a rolling transcript.

    Rules (bias toward misses over false triggers):
    - Ends with ?  OR
    - Starts with interrogative (who/what/when/where/why/how/could/would/can)
    - Contains "walk me through" / "explain" / "how does" / "what is"
    - Addressed to presenter: "you mentioned", "your slide", "in your talk"

    Returns True if the most recent utterance looks like a question.
    """
    INTERROGATIVE_PATTERNS = [
        r'\b(who|what|when|where|why|how|which|whose|whom)\b',
        r'\b(could|would|can|will|should|might)\b.*\b(you|your)\b',
        r'\b(walk me through|explain|tell me about|describe)\b',
        r'\bhow does\b', r'\bwhat is\b', r'\bwhat are\b',
        r'\byou (mentioned|said|showed)\b',
        r'\byour (slide|demo|presentation|point)\b',
    ]

    def __init__(self, min_utterance_chars: int = 20):
        self.min_utterance_chars = min_utterance_chars
        self.compiled = [re.compile(p, re.IGNORECASE) for p in self.INTERROGATIVE_PATTERNS]

    def is_question(self, text: str) -> bool:
        text = text.strip()
        if len(text) < self.min_utterance_chars:
            return False

        # Check if ends with question mark
        if text.endswith('?'):
            return True

        # Check interrogative patterns
        for pattern in self.compiled:
            if pattern.search(text):
                return True

        return False

    def extract_recent_question(self, buffer: str) -> Optional[str]:
        """Extract the most recent question-like utterance from buffer."""
        # Split on sentence boundaries, look at last 2-3 sentences
        sentences = re.split(r'[.!?]+\s+', buffer)
        for sent in reversed(sentences[-3:]):
            if self.is_question(sent):
                return sent.strip()
        return None


# ============================================================================
# Rolling transcript buffer
# ============================================================================
class TranscriptBuffer:
    """
    Maintains a rolling window of transcribed text with timestamps.
    Used for question detection context and RAG queries.
    """
    def __init__(self, max_chars: int = 4000):
        self.max_chars = max_chars
        self._buffer: deque[Tuple[float, str]] = deque()  # (timestamp, text)

    def append(self, text: str, timestamp: float) -> None:
        self._buffer.append((timestamp, text))
        self._trim()

    def _trim(self) -> None:
        total = sum(len(t) for _, t in self._buffer)
        while total > self.max_chars and self._buffer:
            _, removed = self._buffer.popleft()
            total -= len(removed)

    def get_text(self) -> str:
        """Return concatenated transcript text (oldest first)."""
        return ' '.join(t for _, t in self._buffer)

    def get_recent(self, max_chars: int = 1500) -> str:
        """Return most recent text up to max_chars."""
        text = ''
        for _, t in reversed(self._buffer):
            text = t + ' ' + text
            if len(text) >= max_chars:
                return text.strip()
        return text.strip()

    def clear(self) -> None:
        """Empty the buffer — used after a question is processed so the next
        hotkey press starts from fresh speech only (prevents re-answering the
        previous question)."""
        self._buffer.clear()


# ============================================================================
# Orchestration state (global, accessed from lifespan + callbacks)
# ============================================================================
@dataclass
class OrchestrationState:
    audio_manager: Optional[AudioManager] = None
    transcriber: Optional[WhisperTranscriber] = None
    retriever: Optional[Retriever] = None
    llm_client: Optional[LLMClient] = None
    question_detector: Optional[QuestionDetector] = None
    transcript_buffer: Optional[TranscriptBuffer] = None
    executor: Optional[Any] = None  # ThreadPoolExecutor for RAG+LLM
    docs_folder: Optional[str] = None
    running: bool = False


orch_state = OrchestrationState()


# ============================================================================
# Callback handlers (called from sync threads — must be non-blocking)
# ============================================================================
# ============================================================================
# Whisper hallucination / silence-filler filtering
# ============================================================================
_FILLER_BLOCKLIST = {
    "okay", "alright", "thank you", "thanks for watching", "bye", "you",
    "mm-hmm", "got it", "great", "good",
}


def _normalize_chunk(text: str) -> str:
    """Lowercase and strip punctuation/whitespace for whole-chunk comparison."""
    return re.sub(r"[^\w\s]", "", text).strip().lower()


def _is_repetitive(text: str, threshold: float = 0.7) -> bool:
    """True if >`threshold` of the words are duplicates (low unique-word ratio)."""
    words = _normalize_chunk(text).split()
    if len(words) < 2:
        return False
    unique_ratio = len(set(words)) / len(words)
    return unique_ratio < (1.0 - threshold)


def _is_filler_chunk(text: str) -> bool:
    """Drop Whisper silence-hallucinations before they enter the buffer."""
    # Always keep short questions ending with "?" - these are legitimate queries
    if text.strip().endswith('?'):
        return False

    norm = _normalize_chunk(text)
    # Drop very short chunks (15 -> 8 chars) - now shorter questions stay
    if len(norm) < 8:
        return True
    # Exact-match the whole (normalized) chunk against known filler phrases
    if norm in _FILLER_BLOCKLIST:
        return True
    # Drop chunks that are mostly repeated words
    if _is_repetitive(text):
        return True
    return False


def on_transcript(text: str, latency: float):
    """
    Called by WhisperTranscriber for each transcribed chunk.
    Runs in transcriber's background thread — must be fast.
    """
    import time
    timestamp = time.time()

    # 0. Filter Whisper hallucinations / silence filler BEFORE buffering
    if _is_filler_chunk(text):
        print(f"[DEBUG] discarded filler/short chunk: {text!r}", flush=True)
        return

    # 1. Add to rolling buffer
    if orch_state.transcript_buffer:
        orch_state.transcript_buffer.append(text, timestamp)

    # 2. Push transcript to overlay immediately
    enqueue_message({"type": "transcript-update", "text": text, "timestamp": timestamp})

    # 3. Check for question (non-blocking, just pattern match)
    question = None
    if orch_state.question_detector and orch_state.transcript_buffer:
        recent = orch_state.transcript_buffer.get_recent(1500)
        question = orch_state.question_detector.extract_recent_question(recent)
        if question:
            # Submit RAG+LLM to thread pool (non-blocking)
            if orch_state.executor:
                orch_state.executor.submit(
                    process_question_async, question
                )

    print(f"[BENCH] latency={latency:.2f}s detected={bool(question)} text={text!r}", flush=True)


def process_question_async(question: str):
    """
    Runs in thread pool: extract question -> retrieve -> build prompt -> stream LLM.

    `question` here is whatever triggered the run: the raw recent transcript
    buffer (hotkey) or a detected sentence (auto-detect). We do NOT retrieve on
    that raw text — first ask the LLM to extract the actual question.
    """
    import time
    start = time.time()

    if not orch_state.retriever or not orch_state.llm_client:
        return

    # 1. Extract the actual question from the raw transcript via a fast LLM call.
    #    No system prompt — the grounding instructions would be wrong here.
    #    Forgiving: even fragmented/error-prone transcripts should yield a
    #    plausible complete question, not NONE.
    extract_prompt = (
        "Here is a recent meeting transcript, which may be fragmented or "
        "contain transcription errors. Infer the most likely complete question "
        "being asked of the presenter, even if the transcript is partial. "
        "Reply with only the inferred question. Reply NONE only if there is no "
        "discernible topic at all.\n\n"
        f"Transcript:\n{question}"
    )
    try:
        extracted = orch_state.llm_client.complete(extract_prompt, max_tokens=50)
    except Exception as e:
        print(f"[BENCH] question_e2e=error | error=extraction | {e}", flush=True)
        enqueue_message({"type": "error", "message": f"Question extraction failed: {e}"})
        return

    extracted = (extracted or "").strip()
    print(f"[BENCH] extracted_question={extracted!r}", flush=True)

    # 2. Handle the NONE case: no clear question -> do NOT retrieve or answer.
    if extracted.upper() == "NONE":
        print(f"[BENCH] question_e2e=no-question | suggestion_produced=False", flush=True)
        enqueue_message({
            "type": "no-question-detected",
            "message": "No clear question detected in the recent conversation — try speaking your question and pressing again.",
        })
        return

    # 2.5 Clear the transcript buffer now that we've captured a real question,
    #     so the next hotkey press starts from fresh speech only (not a mix of
    #     the old + new question, which would make extraction pick the wrong one).
    if orch_state.transcript_buffer:
        orch_state.transcript_buffer.clear()

    # 3. Retrieve relevant chunks using the EXTRACTED question (not raw buffer)
    retrieve_start = time.time()
    try:
        results = orch_state.retriever.retrieve(extracted, n_results=5)
    except Exception as e:
        retrieve_time = time.time() - retrieve_start
        print(f"[BENCH] question_e2e=error | retrieve={retrieve_time:.2f}s | error=retrieval", flush=True)
        enqueue_message({"type": "error", "message": f"Retrieval failed: {e}"})
        return
    retrieve_time = time.time() - retrieve_start

    if not results:
        print(f"[BENCH] question_e2e=error | retrieve={retrieve_time:.2f}s | suggestion_produced=False | n_results=0", flush=True)
        enqueue_message({"type": "no-relevant-documents", "query": extracted})
        return

    # 4. Build grounded prompt
    context_lines = []
    citations = []
    for i, r in enumerate(results, 1):
        src = r.source_metadata
        fn = src.get("filename", "?")
        sec = src.get("section") or ""
        pg = src.get("page")
        page_str = f" p.{pg}" if pg else ""
        section_str = f" §{sec}" if sec else ""
        header = f"[{i}] {fn}{section_str}{page_str}"
        context_lines.append(f"{header}\n{r.text}\n")
        citations.append({
            "index": i,
            "filename": fn,
            "section": sec,
            "page": pg,
            "chunk_index": src.get("chunk_index"),
            "text": r.text[:200]  # truncated for citation display
        })

    context = "\n".join(context_lines)
    prompt = GROUNDING_TEMPLATE.format(context=context, question=extracted)

    # 5. Stream LLM answer with callback for each token
    full_answer = []
    llm_first_token_time = None

    def on_token(token: str):
        nonlocal llm_first_token_time
        full_answer.append(token)
        enqueue_message({"type": "suggestion-token", "fragment": token})
        if llm_first_token_time is None:
            llm_first_token_time = time.time() - start

    try:
        answer = orch_state.llm_client.stream_answer_callback(prompt, on_token)
    except Exception as e:
        enqueue_message({"type": "error", "message": f"LLM streaming failed: {e}"})
        print(f"[BENCH] question_e2e=error | suggestion_produced=False | error=llm", flush=True)
        return

    # 6. Send final answer with citations
    enqueue_message({
        "type": "suggestion-done",
        "text": answer,
        "citations": citations
    })

    elapsed = time.time() - start
    total_llm_time = time.time() - (start + retrieve_time)
    print(f"[BENCH] question_e2e={elapsed:.2f}s | retrieve={retrieve_time:.2f}s | llm_first_token={llm_first_token_time:.2f}s | llm_total={total_llm_time:.2f}s | n_results={len(results)} | suggestion_produced=True", flush=True)


# ============================================================================
# FastAPI app and WebSocket endpoint
# ============================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: start audio pipeline, background queue drain."""
    import concurrent.futures

    # 1. Initialize components
    orch_state.retriever = Retriever()
    orch_state.llm_client = LLMClient(provider=os.getenv("LLM_PROVIDER", "claude"))
    orch_state.question_detector = QuestionDetector()
    orch_state.transcript_buffer = TranscriptBuffer()
    orch_state.executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)

    # 1.5 Index documents from docs_folder (RAG setup)
    if orch_state.docs_folder:
        docs_path = Path(orch_state.docs_folder)
        if not docs_path.exists():
            print(f"[WARN] Documents folder not found: {docs_path}", flush=True)
        elif not any(docs_path.iterdir()):
            print(f"[WARN] Documents folder is empty: {docs_path}", flush=True)
        else:
            print(f"[DOCS] Indexing documents from: {docs_path}", flush=True)
            try:
                ingester = DocumentIngester(docs_path)
                result = ingester.ingest_folder()
                if result.status.startswith("error"):
                    print(f"[WARN] Indexing error: {result.status}", flush=True)
                else:
                    print(
                        f"[OK] Indexed {len(result.processed_files)} file(s), "
                        f"skipped {len(result.skipped_files)}, "
                        f"removed {len(result.removed_files)}. "
                        f"Total chunks: {result.total_chunks}",
                        flush=True,
                    )
            except Exception as e:
                print(f"[WARN] Document indexing failed: {e}", flush=True)

    # 2. Initialize audio pipeline
    # AudioManager with transcription disabled (we handle it ourselves)
    orch_state.audio_manager = AudioManager(
        mic_aggressiveness=2,
        loopback_aggressiveness=2,
        enable_transcription=False
    )

    # 3. Initialize transcriber with our callback
    # base.en is the default — fast enough to avoid fragmenting speech into
    # chunks that break question extraction. Override with WHISPER_MODEL in .env.
    model = os.getenv("WHISPER_MODEL", "base.en")
    orch_state.transcriber = WhisperTranscriber(
        model_size=model,
        device="cpu",
        compute_type="int8",
        on_transcript=on_transcript
    )

    # 4. Start transcriber
    orch_state.transcriber.start()

    # 5. Start audio capture directly in its own dedicated daemon thread.
    #    AudioManager launches its own daemon capture threads internally and
    #    start_capture() returns immediately, so we do NOT route it through the
    #    shared ThreadPoolExecutor — that executor is reserved exclusively for
    #    RAG+LLM work (process_question_async). Routing a long-lived capture
    #    call through the 2-worker executor would starve question processing and
    #    deadlock on overlapping questions.
    def run_audio():
        def feed(audio_bytes):
            print(f"[DEBUG] on_speech fired: {len(audio_bytes)} bytes", flush=True)
            orch_state.transcriber.feed_audio(audio_bytes)
        try:
            orch_state.audio_manager.start_capture(on_speech=feed)
        except Exception as e:
            print(f"[orchestration] Audio capture error: {e}")
            enqueue_message({"type": "error", "message": f"Audio capture failed: {e}"})

    orch_state.running = True
    capture_thread = threading.Thread(target=run_audio, daemon=True)
    capture_thread.start()

    # 6. Background task: drain sync message queue → broadcast to WS clients
    async def queue_drain_task():
        while orch_state.running:
            try:
                msgs = await message_queue.drain()
                if msgs:
                    print(f"[DEBUG] draining {len(msgs)} messages", flush=True)
                for msg in msgs:
                    await manager.broadcast(msg)
                await asyncio.sleep(0.05)  # 20 Hz
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[orchestration] Queue drain error: {e}")
                await asyncio.sleep(0.1)

    drain_task = asyncio.create_task(queue_drain_task())

    yield

    # 7. Cleanup on shutdown
    orch_state.running = False
    drain_task.cancel()

    if orch_state.transcriber:
        orch_state.transcriber.stop()
    if orch_state.audio_manager:
        orch_state.audio_manager.stop()
    if orch_state.executor:
        orch_state.executor.shutdown(wait=True)


app = FastAPI(lifespan=lifespan)


@app.websocket("/ws/overlay")
async def overlay_websocket(websocket: WebSocket):
    """
    Main channel to the Electron overlay.
    Receives: {"type": "user-input", "action": "..."}, {"type": "assist-request"}
    Sends: transcript-update, suggestion-token, suggestion-done, no-relevant-documents, error
    """
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            payload = json.loads(data)
            action = payload.get("type")
            if action == "ping":
                await manager.send(websocket, {"type": "pong"})
            elif action == "user-input":
                cmd = payload.get("action")
                if cmd == "close":
                    await websocket.close()
            elif action == "assist-request":
                # Manual trigger: grab recent transcript and run RAG+LLM
                if orch_state.transcript_buffer and orch_state.executor:
                    recent = orch_state.transcript_buffer.get_recent(1500)
                    if recent and recent.strip():
                        orch_state.executor.submit(process_question_async, recent)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)


# ============================================================================
# Utility functions for sync callbacks
# ============================================================================
def emit_transcript(text: str):
    enqueue_message({"type": "transcript-update", "text": text})


def emit_suggestion_token(fragment: str):
    enqueue_message({"type": "suggestion-token", "fragment": fragment})


def emit_suggestion_done(text: str, citations: Optional[List[Dict]] = None):
    enqueue_message({
        "type": "suggestion-done",
        "text": text,
        "citations": citations or []
    })


def emit_no_relevant_documents(query: str):
    enqueue_message({"type": "no-relevant-documents", "query": query})


def emit_error(message: str):
    enqueue_message({"type": "error", "message": message})


# ============================================================================
# Entry point
# ============================================================================
def _check_port_available(port: int) -> bool:
    """Return True if the port is freely bindable, False if already in use."""
    import socket
    try:
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        test_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        test_sock.bind(("127.0.0.1", port))
        test_sock.close()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8765"))

    # Read docs folder from positional arg or env var BEFORE uvicorn starts
    if len(sys.argv) > 1:
        orch_state.docs_folder = sys.argv[1]
    else:
        orch_state.docs_folder = os.getenv("DOCS_FOLDER")

    if not _check_port_available(port):
        print(
            f"[ERROR] Port {port} is already in use - another Meeting Copilot backend "
            f"may be running. Close it and try again, or set PORT=8766 in .env.",
            flush=True,
        )
        sys.exit(1)

    uvicorn.run(app, host="127.0.0.1", port=port)