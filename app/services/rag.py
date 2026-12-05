from sqlalchemy import select, text, or_, func, cast, desc
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.orm import selectinload
from typing import List, Dict, Union, Optional
from app.models.chunk import Chunk
from app.models.document import Document
from app.models.section import DocumentSection
from app.models.knowledge_graph import Concept, HyperEdge, HyperEdgeMember
from app.services.embedder import EmbedderService
from app.services.llm_client import get_llm_client, LLMError
from app.services import reranker
from config.settings import settings, LLMProvider
import json
import logging
import re

logger = logging.getLogger(__name__)

# Context window sizes keyed by model-name prefix. Matched longest-prefix-first,
# so "gpt-4o-mini" resolves to "gpt-4o" (128k), not "gpt-4" (8k).
_MODEL_CTX = {
    "gpt-3.5": 16385,
    "gpt-4": 8192,
    "gpt-4-turbo": 128000,
    "gpt-4o": 128000,
    "gpt-4.1": 1047576,
    "gpt-5": 400000,
    "o1": 200000,
    "o3": 200000,
    "o4": 200000,
    "claude": 200000,
    "llama": 8192,
    "mistral": 32768,
    "qwen": 32768,
    "gemma": 8192,
    "deepseek": 65536,
    "default": 8192,
}

RRF_K = 60  # the standard Reciprocal Rank Fusion constant
MMR_LAMBDA = 0.7  # relevance vs. diversity
_MAX_POOL = 200
_MAX_QUERY_WORDS = 32

# pgvector >= 0.8 supports iterative index scans; resolved once per process.
_ITERATIVE_SCAN: Optional[bool] = None

_GROUNDED_SYSTEM_PROMPT = """You are a helpful assistant that answers questions using ONLY the numbered passages in the provided context.
If the answer is not in the context, say so plainly instead of guessing.
Cite the passages that support each claim with their number in square brackets, e.g. [1] or [2][3]. Only cite numbers that appear in the context.
Be thorough without padding, and use markdown (bold, lists, headers) when it helps structure the answer."""

_WEB_SYSTEM_PROMPT = """You are a helpful assistant. Use the provided numbered Document passages and Web Search Results to answer the user's question.
If the information is not in the context, say so.
Cite document passages by their number in square brackets, e.g. [1], and web results as [Web Source: Title].
Be thorough without padding."""

_VANILLA_SYSTEM_PROMPT = """You are a helpful assistant. Answer the user's questions to the best of your ability.
Provide detailed and comprehensive answers. Use markdown (bold, lists, headers) to structure your response."""

_CONDENSE_SYSTEM_PROMPT = """You rewrite a follow-up question into a standalone search query.
Resolve pronouns and references ("it", "the second one", "that method") using the conversation.
Keep the user's language. Output ONLY the rewritten question on a single line, with no explanation.
If the question is already standalone, output it unchanged."""

_NO_CONTEXT_ANSWER = "No relevant documents or web results found for this query."


def _count_tokens(text: str, model: str = "") -> int:
    try:
        import tiktoken
        try:
            enc = tiktoken.encoding_for_model(model)
        except Exception:
            enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except ImportError:
        # Rough approximation when tiktoken is unavailable
        return len(text) // 4


def _model_ctx_size(model: str, provider: str = "") -> int:
    """Context window for the active model, in tokens.

    Local models are named generically ("local-model"), so no prefix matches
    and the 8192 default applies - well under llama.cpp's configured window.
    The budget guard then trims chunks that would actually have fitted, and
    in the worst case drops every chunk, producing an answer with no document
    context and no citations. Trust the configured value for llama.cpp.
    """
    if provider == LLMProvider.LLAMACPP:
        return getattr(settings, "LLAMACPP_NUM_CTX", 8192)

    m = (model or "").lower()
    # Provider-qualified names ("openai/gpt-4o", "meta-llama/llama-3") match on the last segment.
    m = m.rsplit("/", 1)[-1]
    best = None
    for prefix in _MODEL_CTX:
        if prefix != "default" and m.startswith(prefix) and (best is None or len(prefix) > len(best)):
            best = prefix
    return _MODEL_CTX[best or "default"]


def _candidate_pool(top_k: int) -> int:
    pool = top_k * max(1, settings.RETRIEVAL_CANDIDATE_MULTIPLIER)
    return max(top_k, settings.RETRIEVAL_MIN_CANDIDATES, min(pool, _MAX_POOL))


def _rrf(ranked_lists: List[List[Chunk]]):
    """Reciprocal Rank Fusion. No score floor: a passage found by only one
    method is a legitimate candidate even when the other method also found
    the top result (a floor at half the top score used to discard every
    single-method hit below rank 0 in exactly that case)."""
    scores: Dict = {}
    chunk_map: Dict = {}
    for ranked in ranked_lists:
        for pos, chunk in enumerate(ranked):
            scores[chunk.id] = scores.get(chunk.id, 0.0) + 1.0 / (RRF_K + pos + 1)
            chunk_map[chunk.id] = chunk
    order = sorted(scores, key=lambda cid: scores[cid], reverse=True)
    return [(chunk_map[cid], scores[cid]) for cid in order]


def _strip_reasoning(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


class RAGService:
    def __init__(self, db_session):
        self.db = db_session
        self.embedder = EmbedderService()
        self.llm = get_llm_client()


    def _generate_search_queries(self, question: str, history: List) -> List[str]:
        """Generates optimized search queries based on user question and history."""
        system_prompt = """You are an expert Search Query Generator.
Your task is to generate 1 to 2 optimized web search queries to find the answer to the user's question.
If the request is simple, generate only 1 query.
If complex, generate maximum 2 specific queries.
IMPORTANT: Ignore any context related to 'Mnemos', 'assistant', or internal system names unless explicitly relevant. Focus purely on the user's topic.
Output ONLY the queries, one per line. Do not include numbering or bullets."""

        # Build prompt context
        prompt = f"User Question: {question}\n\n"
        if history:
             prompt += "Conversation Context:\n" + "\n".join([f"{m.role}: {m.content}" for m in history[-3:]]) + "\n\n"

        prompt += "Generate search queries:"

        try:
            response = self.llm.chat(system=system_prompt, messages=[{"role": "user", "content": prompt}])
            queries = [q.strip() for q in response.split('\n') if q.strip()]
            return queries[:2] # Limit to 2 max
        except Exception as e:
            logger.warning(f"Query generation failed: {e}")
            return [question] # Fallback to original question

    def _retrieve_via_graph(self, query: str, document_ids: List[str] = None, top_k: int = 3) -> List[Union[DocumentSection, Chunk]]:
        """
        Retrieves context via Knowledge Graph Traversal.
        Returns real DocumentSection and Chunk objects (no fake wrappers).
        """
        from app.services import embedding_record
        if not embedding_record.vectors_usable():
            # Concept vectors are in another model's space (contract section 2):
            # a nearest-concept lookup would return confident nonsense.
            logger.info("[GraphRAG] Skipped: library embedding model does not match the configuration")
            return []

        query_embedding = self.embedder.embed_query(query)

        stmt = select(Concept).order_by(
            Concept.embedding.cosine_distance(query_embedding)
        ).limit(top_k)
        concepts = self.db.execute(stmt).scalars().all()

        if not concepts:
            return []

        logger.info(f"[GraphRAG] Found concepts: {[c.name for c in concepts]}")

        stmt = (
            select(HyperEdgeMember, HyperEdge, DocumentSection, Chunk)
            .join(HyperEdge, HyperEdge.id == HyperEdgeMember.hyper_edge_id)
            .outerjoin(DocumentSection, DocumentSection.id == HyperEdge.source_section_id)
            .outerjoin(Chunk, Chunk.id == HyperEdge.source_chunk_id)
            .where(HyperEdgeMember.concept_id.in_([c.id for c in concepts]))
            .limit(5 * len(concepts))
        )
        if document_ids:
            stmt = stmt.where(HyperEdge.source_document_id.in_(document_ids))

        rows = self.db.execute(stmt).all()

        results: List[Union[DocumentSection, Chunk]] = []
        seen_ids = set()
        for _mem, _edge, section, chunk in rows:
            if section is not None and section.id is not None and section.id not in seen_ids:
                seen_ids.add(section.id)
                results.append(section)
            elif chunk is not None and chunk.id is not None and chunk.id not in seen_ids:
                seen_ids.add(chunk.id)
                results.append(chunk)

        return results

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def _supports_iterative_scan(self) -> bool:
        global _ITERATIVE_SCAN
        if _ITERATIVE_SCAN is None:
            try:
                version = self.db.execute(
                    text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
                ).scalar() or ""
                parts = tuple(int(x) for x in re.findall(r"\d+", version)[:2])
                _ITERATIVE_SCAN = parts >= (0, 8)
            except Exception as e:
                logger.warning(f"[Retrieval] Could not read pgvector version: {e}")
                _ITERATIVE_SCAN = False
        return _ITERATIVE_SCAN

    def _vector_candidates(self, query_embedding, uuid_list, pool, eager) -> List[Chunk]:
        """Nearest chunks by cosine distance, restricted to `uuid_list` if given.

        An HNSW scan finds its ef_search nearest neighbours across the WHOLE
        table and filters afterwards, so when the selected documents are a
        small slice of a large library it can return far fewer rows than
        asked for - or none. Three defences: a wider ef_search, pgvector 0.8's
        iterative scan (keeps scanning until the filter is satisfied), and an
        exact-scan fallback when the result is still short.
        """
        try:
            with self.db.begin_nested():
                self.db.execute(text(f"SET LOCAL hnsw.ef_search = {int(min(max(40, pool), 1000))}"))
                if uuid_list and self._supports_iterative_scan():
                    self.db.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
        except Exception as e:
            logger.warning(f"[Retrieval] Could not tune HNSW scan: {e}")

        distance = Chunk.embedding.cosine_distance(query_embedding)
        stmt = select(Chunk, distance.label("distance")).options(eager).where(Chunk.embedding.isnot(None))
        if uuid_list:
            stmt = stmt.where(Chunk.document_id.in_(uuid_list))
        rows = self.db.execute(stmt.order_by(distance).limit(pool)).all()

        if uuid_list and len(rows) < pool:
            available = self.db.execute(
                select(func.count()).select_from(Chunk)
                .where(Chunk.document_id.in_(uuid_list), Chunk.embedding.isnot(None))
            ).scalar() or 0
            if available > len(rows):
                logger.info(f"[Retrieval] Filtered vector search returned {len(rows)}/{available}; using exact scan")
                rows = self._exact_vector_scan(query_embedding, uuid_list, pool, eager)

        # relaxed_order may return slightly out-of-order rows: rank by distance here.
        rows = sorted(rows, key=lambda r: r[1])
        return [r[0] for r in rows]

    def _exact_vector_scan(self, query_embedding, uuid_list, pool, eager):
        # MATERIALIZED stops the planner from pushing the ORDER BY into the
        # HNSW index, forcing an exact distance sort over just the selection.
        scoped = (
            select(Chunk.id.label("id"), Chunk.embedding.label("embedding"))
            .where(Chunk.document_id.in_(uuid_list), Chunk.embedding.isnot(None))
            .cte("scoped_chunks")
            .prefix_with("MATERIALIZED")
        )
        distance = scoped.c.embedding.cosine_distance(query_embedding)
        ranked = self.db.execute(
            select(scoped.c.id, distance.label("distance")).order_by(distance).limit(pool)
        ).all()
        if not ranked:
            return []
        by_id = {
            c.id: c for c in self.db.execute(
                select(Chunk).options(eager).where(Chunk.id.in_([r[0] for r in ranked]))
            ).scalars().all()
        }
        return [(by_id[r[0]], r[1]) for r in ranked if r[0] in by_id]

    def _keyword_candidates(self, query, uuid_list, pool, eager) -> List[Chunk]:
        """Full-text candidates, matched in each document's own language.

        - Config: every chunk's search_vector was built with
          chunk_ts_config(language) by the DB trigger, so the query is parsed
          with the same configs - one tsquery per language present in scope.
          (Query-time language detection used to fall back to 'english' where
          indexing fell back to 'simple', silently breaking those documents.)
        - Semantics: OR, not AND. plainto_tsquery required every word of a
          conversational question to appear in one chunk, so it rarely
          matched; ts_rank_cd still ranks chunks matching more words higher.
        """
        words = re.findall(r"\w+", query)[:_MAX_QUERY_WORDS]
        if not words:
            return []
        ts_text = " or ".join(words)

        cfg_stmt = select(func.chunk_ts_config(Document.language)).distinct()
        if uuid_list:
            cfg_stmt = cfg_stmt.where(Document.id.in_(uuid_list))
        configs = [str(r[0]) for r in self.db.execute(cfg_stmt).all() if r[0]]
        configs = [c for c in configs if re.fullmatch(r"[A-Za-z_.]+", c)]
        if not configs:
            return []

        queries = [func.websearch_to_tsquery(cast(cfg, REGCONFIG), ts_text) for cfg in configs]
        match = or_(*[Chunk.search_vector.op("@@")(q) for q in queries])
        ranks = [func.ts_rank_cd(Chunk.search_vector, q, 1) for q in queries]
        rank = ranks[0] if len(ranks) == 1 else func.greatest(*ranks)

        stmt = select(Chunk).options(eager).where(match)
        if uuid_list:
            stmt = stmt.where(Chunk.document_id.in_(uuid_list))
        stmt = stmt.order_by(desc(rank), Chunk.id).limit(pool)
        return list(self.db.execute(stmt).scalars().all())

    def _rank_and_select(self, query, query_embedding, fused, top_k) -> List[Chunk]:
        """Rerank the head of the fused list (if a reranker is available), then
        pick `top_k` with MMR so near-duplicate passages don't crowd out
        distinct ones. Sets `_score` (0-1, for display) on each selected chunk.
        """
        import numpy as np

        pool = [c for c, _ in fused[:max(settings.RERANK_CANDIDATES, top_k)]]
        fused_scores = [s for _, s in fused[:len(pool)]]

        dim = next((len(c.embedding) for c in pool if c.embedding is not None),
                   len(query_embedding) if query_embedding is not None else 1)

        def unit(v):
            a = np.zeros(dim, dtype=float) if v is None else np.asarray(v, dtype=float)
            n = np.linalg.norm(a)
            return a / n if n > 0 else a

        emb = np.stack([unit(c.embedding) for c in pool])
        # No query vector when the guard made retrieval keyword-only. Chunk-to-chunk
        # similarity (MMR diversity) is still valid: all chunks share one space.
        cosine = emb @ unit(query_embedding) if query_embedding is not None else None

        # Relevance must keep its real spread: min-max scaling would pin the
        # weakest candidate to 0 and let any near-duplicate of the top hit
        # beat it. Cross-encoder scores are already 0-1 (sigmoid); RRF scores
        # are scaled by the best one (rank 0 -> 1.0, rank 30 -> ~0.67).
        rerank_scores = reranker.rerank(query, [c.content for c in pool])
        if rerank_scores is not None:
            relevance = [max(0.0, min(1.0, s)) for s in rerank_scores]
            display = rerank_scores
        else:
            top = max(fused_scores)
            relevance = [s / top for s in fused_scores]
            display = [float(x) for x in cosine] if cosine is not None else relevance

        rel = np.asarray(relevance)
        sims = emb @ emb.T
        selected: List[int] = []
        remaining = list(range(len(pool)))
        max_sim = np.full(len(pool), -np.inf)
        while remaining and len(selected) < top_k:
            div = np.where(np.isfinite(max_sim), max_sim, 0.0)
            scores = MMR_LAMBDA * rel - (1 - MMR_LAMBDA) * div
            best = max(remaining, key=lambda i: scores[i])
            selected.append(best)
            remaining.remove(best)
            max_sim = np.maximum(max_sim, sims[best])

        # MMR decides WHICH passages; priority (what the budget fit keeps
        # first) follows relevance.
        selected.sort(key=lambda i: relevance[i], reverse=True)
        out = []
        for i in selected:
            chunk = pool[i]
            chunk._score = max(0.0, min(1.0, float(display[i])))
            # Chunks are identity-mapped per session: clear a neighbour flag
            # left over from an earlier search in the same session.
            chunk._is_context_neighbor = False
            out.append(chunk)
        return out

    def _with_neighbors(self, selected: List[Chunk], eager) -> List[Chunk]:
        """Append chunk_index ±1 neighbours (flagged) so passages read in context."""
        if not selected:
            return selected
        pairs = {(c.document_id, c.chunk_index + d) for c in selected for d in (-1, 1)}
        conds = [(Chunk.document_id == d) & (Chunk.chunk_index == i) for d, i in pairs]
        neighbors = self.db.execute(select(Chunk).options(eager).where(or_(*conds))).scalars().all()
        seen = {c.id for c in selected}
        out = list(selected)
        for n in sorted(neighbors, key=lambda c: (str(c.document_id), c.chunk_index)):
            if n.id not in seen:
                seen.add(n.id)
                n._is_context_neighbor = True
                n._score = None
                out.append(n)
        return out

    def search_similar_chunks(
        self,
        query: str,
        document_ids: List[str] = None,
        top_k: int = 10
    ) -> List[Chunk]:
        """
        Hybrid retrieval, LLM-free:
        over-retrieve (vector + keyword) -> RRF -> optional cross-encoder
        rerank -> MMR selection of top_k -> ±1 neighbour expansion.

        Returns the selected chunks in priority order, followed by neighbour
        chunks flagged `_is_context_neighbor`.
        """
        from app.services import embedding_record
        # On a model mismatch the stored vectors are in another space, so the
        # vector pass is skipped and retrieval is keyword-only (contract section 2).
        # The guard logs the ERROR; this never raises.
        use_vectors = embedding_record.vectors_usable()
        query_embedding = self.embedder.embed_query(query) if use_vectors else None

        uuid_list = None
        if document_ids:
            from uuid import UUID
            uuid_list = [UUID(d) if isinstance(d, str) else d for d in document_ids]

        eager = selectinload(Chunk.document).selectinload(Document.sections)
        pool = _candidate_pool(top_k)

        vec = self._vector_candidates(query_embedding, uuid_list, pool, eager) if use_vectors else []
        kw = self._keyword_candidates(query, uuid_list, pool, eager)
        logger.info(f"[Retrieval] pool={pool} vector={len(vec)} keyword={len(kw)}")

        fused = _rrf([vec, kw])
        if not fused:
            return []

        selected = self._rank_and_select(query, query_embedding, fused, top_k)
        return self._with_neighbors(selected, eager)

    # ------------------------------------------------------------------
    # Chat pipeline (shared by query and stream_query)
    # ------------------------------------------------------------------

    def _condense_question(self, question: str, history: List) -> str:
        """Standalone rewrite of a follow-up question, for retrieval only.

        "And the second one?" embeds to nothing useful; the rewrite resolves it
        against the conversation. The model still answers the original
        question. No history -> no call. Any failure or odd output -> the
        original question, so this can never make retrieval worse than before.
        """
        if not history:
            return question
        convo = "\n".join(
            f"{'User' if m.role == 'user' else 'Assistant'}: {(m.content or '')[:1000]}"
            for m in history[-4:]
        )
        prompt = f"Conversation:\n{convo}\n\nFollow-up question: {question}\n\nStandalone question:"
        try:
            out = self.llm.chat(system=_CONDENSE_SYSTEM_PROMPT, messages=[{"role": "user", "content": prompt}])
        except Exception as e:
            logger.warning(f"[Retrieval] Question rewrite failed, using original: {e}")
            return question

        lines = [l.strip() for l in _strip_reasoning(out).splitlines() if l.strip()]
        if len(lines) != 1:
            return question
        rewritten = re.sub(r"^(standalone question|question)\s*:\s*", "", lines[0], flags=re.I).strip().strip('"').strip()
        if not rewritten or len(rewritten) > 400:
            return question
        logger.info(f"[Retrieval] Rewrote follow-up: {question!r} -> {rewritten!r}")
        return rewritten

    def _retrieve(self, question, document_ids, top_k, use_graph_rag):
        """Standard hybrid retrieval + optional graph retrieval."""
        import time

        chunks = []
        t0 = time.time()
        if document_ids and len(document_ids) > 0:
            chunks = self.search_similar_chunks(question, document_ids, top_k)
            logger.info(f"[Retrieval] Found {len(chunks)} chunks in {time.time() - t0:.2f}s")

        graph_sections = []
        if use_graph_rag:
            t_graph = time.time()
            logger.info("[Retrieval] Executing Graph-RAG...")
            graph_sections = self._retrieve_via_graph(question, document_ids=document_ids, top_k=3)
            logger.info(f"[Retrieval] Graph found {len(graph_sections)} sections in {time.time() - t_graph:.2f}s")

        if not chunks and not graph_sections:
            logger.info("[Retrieval] Skipped (No docs selected and no graph results)")

        return chunks, graph_sections

    @staticmethod
    def _format_history(history) -> str:
        return "\n".join(
            f"[Previous {'User' if m.role == 'user' else 'Assistant'}]: {m.content}"
            for m in history or []
        )

    def _assemble_user_prompt(self, conversation_context, rag_context, question):
        """Assemble the user prompt from its parts. Single source of truth for
        the initial build and every budget-fit rebuild."""
        parts = []
        if conversation_context:
            parts.append(f"Previous Conversation:\n{conversation_context}\n")
        if rag_context:
            parts.append(f"Context from Documents and Web:\n{rag_context}\n")
        parts.append(f"Current Question: {question}")
        return "\n".join(parts)

    def _render(self, bundle, history, chunks, include_web=True):
        """(user_prompt, rag_context, sources) for one candidate cut of the bundle.

        Trimming works on ranked chunks, not passages: a run of adjacent hits
        merged into one passage must still be trimmable piece by piece.
        """
        from app.services.rag_context import build_passages, render_context

        passages = build_passages(chunks, bundle["graph_sections"])
        rag_context, sources = render_context(passages, bundle["overlap"])
        if include_web and bundle["web_context"]:
            rag_context += "\n\n=== WEB SEARCH RESULTS ===\n" + bundle["web_context"]
            sources = sources + bundle["web_sources"]
        user_prompt = self._assemble_user_prompt(self._format_history(history), rag_context, bundle["question"])
        return user_prompt, rag_context, sources

    def _apply(self, bundle, history, chunks, include_web, rendered=None):
        user_prompt, rag_context, sources = rendered or self._render(bundle, history, chunks, include_web)
        bundle.update(history=history, chunks=chunks, include_web=include_web,
                      user_prompt=user_prompt, rag_context=rag_context, sources=sources,
                      conversation_context=self._format_history(history))

    def _build_prompt(self, question, chunks, graph_sections, conversation_history,
                      system_prompt, web_search, images, document_ids):
        """Build system+user prompt: numbered passage context, optional web
        search, conversation history, system-prompt selection and memory
        injection. Returns a mutable bundle consumed by _fit_to_budget and the
        generators; {"proceed": False} for the no-context / non-vanilla /
        no-image abort case."""
        import time
        from app.services.chunker import ChunkerService

        _, overlap = ChunkerService._get_chunk_settings()
        chunks = list(chunks or [])
        graph_sections = list(graph_sections or [])

        search_queries, web_context, web_sources = [], "", []
        if web_search:
            from app.services.web_search import WebSearchService
            search_service = WebSearchService()

            t_web = time.time()
            logger.info("[Web] Generating search queries...")
            search_queries = self._generate_search_queries(question, conversation_history)
            logger.info(f"[Web] Generated queries:\n{json.dumps(search_queries, indent=2)}")

            all_web_context = []
            for q in search_queries:
                logger.info(f"[Web] Executing Search: {q}")
                web_results = search_service.search(q)
                if web_results["context"]:
                    all_web_context.append(f"Query: {q}\n{web_results['context']}")
                    web_sources.extend(web_results["sources"])

            if all_web_context:
                web_context = "\n\n".join(all_web_context)
                if not system_prompt:
                    system_prompt = _WEB_SYSTEM_PROMPT

            logger.info(f"[Web] Finished in {time.time() - t_web:.2f}s. Sources: {len(all_web_context)}")

        has_context = bool(chunks) or bool(graph_sections) or bool(web_context)

        # Abort only when there is genuinely nothing to work with.
        if not has_context:
            is_vanilla = (not document_ids) and (not web_search)
            if not images and not is_vanilla:
                return {"proceed": False}

        history = list(conversation_history or [])
        context_warning = None
        if len(history) >= 8:
            context_warning = f"Conversation history is getting long ({len(history)} messages). Consider starting a new conversation for better performance."

        if not system_prompt:
            system_prompt = _GROUNDED_SYSTEM_PROMPT if has_context else _VANILLA_SYSTEM_PROMPT

        # Inject User Memories (counted against the budget: they are part of
        # the system prompt the budget fit measures).
        from app.models.user_preferences import UserPreferences
        from app.models.memory import UserMemory
        prefs = self.db.query(UserPreferences).first()
        if prefs and prefs.memory_enabled:
            memories = self.db.query(UserMemory).all()
            if memories:
                mem_text = "\n".join([f"- {m.content}" for m in memories])
                system_prompt += f"\n\nUser Profile / Memories:\n{mem_text}"
                logger.info(f"[Memory] Injected {len(memories)} user memories.")

        bundle = {
            "proceed": True,
            "system_prompt": system_prompt,
            "question": question,
            "search_queries": search_queries,
            "context_warning": context_warning,
            "web_context": web_context,
            "web_sources": web_sources,
            "overlap": overlap,
            "graph_sections": graph_sections,
        }
        self._apply(bundle, history, chunks, include_web=True)

        logger.info(f"[Context] Chunks: {len(chunks)} | Docs/Web: {len(bundle['rag_context'])} chars | "
                    f"History: {len(bundle['conversation_context'])} chars | Prompt Total: {len(bundle['user_prompt'])} chars")
        return bundle

    def _fit_to_budget(self, bundle):
        """Fit the user prompt into the model's context window.

        What is trimmed, in order, until it fits:
          1. conversation history, oldest first, down to the last exchange;
          2. retrieved chunks, lowest-priority first - context neighbours,
             then the least relevant hits (binary search: O(log n) renders);
          3. the remaining history;
          4. web results.
        Documents outrank stale history: a long chat must not silently turn
        into an ungrounded one. The system prompt (including memories) and the
        question are never trimmed; they are charged against the budget.
        """
        from app.models.user_preferences import UserPreferences

        try:
            _llm_prefs = self.db.query(UserPreferences).first()
            reserve_tokens = _llm_prefs.llm_max_tokens if _llm_prefs else 4096
        except Exception:
            reserve_tokens = 4096
        model_name = self.llm.model or ""
        ctx_size = _model_ctx_size(model_name, getattr(self.llm, 'provider', ''))
        budget = ctx_size - reserve_tokens - _count_tokens(bundle["system_prompt"], model_name)

        def fits(rendered):
            return _count_tokens(rendered[0], model_name) <= budget

        if _count_tokens(bundle["user_prompt"], model_name) <= budget:
            return

        history = list(bundle["history"])
        ranked = list(bundle["chunks"])  # priority order: hits by relevance, then neighbours
        web = bool(bundle["web_context"])

        # 1. Oldest history first, keeping the last exchange.
        while len(history) > 2:
            history.pop(0)
            rendered = self._render(bundle, history, ranked, web)
            if fits(rendered):
                self._log_trim(bundle, history, ranked, web, budget)
                return self._apply(bundle, history, ranked, web, rendered)

        # 2-4. Search the chunk cut at progressively leaner settings. A level
        # is accepted once at least one chunk fits (or there are none to
        # keep); the last level is accepted whatever fits. Graph-RAG results
        # are always kept, as before.
        levels = [(history, web), ([], web), ([], False)]
        seen_levels = set()
        for n, (hist, use_web) in enumerate(levels):
            key = (len(hist), use_web)
            if key in seen_levels:
                continue
            seen_levels.add(key)

            keep, rendered = self._largest_fitting_prefix(bundle, hist, ranked, use_web, fits)
            last = n == len(levels) - 1
            if rendered is not None and (keep > 0 or not ranked or last):
                self._log_trim(bundle, hist, ranked[:keep], use_web, budget)
                return self._apply(bundle, hist, ranked[:keep], use_web, rendered)

        # Nothing fits even with no chunks, history or web: send the lean
        # prompt anyway and let the provider report the overflow.
        self._apply(bundle, [], [], False)
        logger.warning(f"[Context] Prompt exceeds budget ({budget} tokens) even with no passages or history")

    def _largest_fitting_prefix(self, bundle, history, ranked, use_web, fits):
        """Largest k such that ranked[:k] fits; prompt tokens grow with k, so
        binary search assembles the prompt O(log n) times. Returns
        (k, rendered), or (0, None) if even k=0 does not fit."""
        rendered0 = self._render(bundle, history, [], use_web)
        if not fits(rendered0):
            return 0, None
        best, best_rendered = 0, rendered0
        lo, hi = 1, len(ranked)
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = self._render(bundle, history, ranked[:mid], use_web)
            if fits(candidate):
                best, best_rendered = mid, candidate
                lo = mid + 1
            else:
                hi = mid - 1
        return best, best_rendered

    def _log_trim(self, bundle, history, chunks, web, budget):
        logger.info(
            f"[Context] Trimmed to budget ({budget} tokens): history {len(bundle['history'])}->{len(history)}, "
            f"chunks {len(bundle['chunks'])}->{len(chunks)}, web {'kept' if web else 'dropped'}"
        )

    def _prepare(self, question, document_ids, top_k, conversation_history,
                 system_prompt, web_search, use_graph_rag, images):
        """Everything up to generation, shared by query() and stream_query():
        follow-up rewrite -> retrieve -> build prompt -> fit to budget."""
        retrieval_query = question
        if (document_ids or use_graph_rag) and conversation_history:
            retrieval_query = self._condense_question(question, conversation_history)

        chunks, graph_sections = self._retrieve(retrieval_query, document_ids, top_k, use_graph_rag)

        bundle = self._build_prompt(
            question=question,
            chunks=chunks,
            graph_sections=graph_sections,
            conversation_history=conversation_history,
            system_prompt=system_prompt,
            web_search=web_search,
            images=images,
            document_ids=document_ids,
        )
        if bundle["proceed"]:
            self._fit_to_budget(bundle)
        return bundle

    def query(
        self,
        question: str,
        document_ids: List[str] = None,
        top_k: int = 10,
        conversation_history: List = None,
        system_prompt: str = None,
        web_search: bool = False,
        use_graph_rag: bool = False,
        images: List[str] = None
    ) -> Dict:
        """Full RAG flow, single response. See _prepare for the pipeline."""
        import time

        start_time = time.time()
        logger.info(f"--- START RAG QUERY: '{question}' ---")

        bundle = self._prepare(question, document_ids, top_k, conversation_history,
                               system_prompt, web_search, use_graph_rag, images)

        if not bundle["proceed"]:
            logger.warning("[RAG] No context found and not in vanilla mode. Aborting.")
            return {
                "answer": _NO_CONTEXT_ANSWER,
                "sources": [],
                "context_warning": None,
            }

        answer = self._generate(bundle["system_prompt"], bundle["user_prompt"], images)

        total_time = time.time() - start_time
        logger.info(f"--- FINISHED RAG QUERY in {total_time:.2f}s ---")

        return {
            "answer": answer,
            "sources": bundle["sources"],
            "context_warning": bundle["context_warning"],
            "search_queries": bundle["search_queries"] if web_search else [],
        }

    def _generate(self, system_prompt, user_prompt, images):
        """Single LLM generation call."""
        import time

        logger.info("[LLM] Sending request to model...")
        t_llm = time.time()
        response = self.llm.chat(
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            images=images
        )
        logger.info(f"[LLM] Response received in {time.time() - t_llm:.2f}s.")
        return response

    def _build_hierarchical_context(self, chunks, graph_results):
        """Delegates to rag_context; kept as a method for existing callers."""
        from app.services.rag_context import build_hierarchical_context
        return build_hierarchical_context(self.db, chunks, graph_results)

    def stream_query(
        self,
        question: str,
        document_ids: List[str] = None,
        top_k: int = 10,
        conversation_history: List = None,
        system_prompt: str = None,
        web_search: bool = False,
        use_graph_rag: bool = False,
    ):
        """
        Same pipeline as query() (shared _prepare), streamed.
        Yields dicts:
          {"type": "metadata", "sources": [...], "search_queries": [...]}
          {"type": "token", "delta": "..."}
          {"type": "done", "answer": "<full accumulated text>"}
        """
        bundle = self._prepare(question, document_ids, top_k, conversation_history,
                               system_prompt, web_search, use_graph_rag, None)

        if not bundle["proceed"]:
            logger.warning("[RAG] No context found and not in vanilla mode. Aborting.")
            yield {"type": "metadata", "sources": [], "search_queries": []}
            yield {"type": "token", "delta": _NO_CONTEXT_ANSWER}
            yield {"type": "done", "answer": _NO_CONTEXT_ANSWER}
            return

        yield {"type": "metadata", "sources": bundle["sources"], "search_queries": bundle["search_queries"]}

        accumulated = ""
        for token in self.llm.stream_chat(system=bundle["system_prompt"],
                                          messages=[{"role": "user", "content": bundle["user_prompt"]}]):
            accumulated += token
            yield {"type": "token", "delta": token}

        yield {"type": "done", "answer": accumulated}
