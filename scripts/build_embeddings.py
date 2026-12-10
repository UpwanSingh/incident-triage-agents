"""Precompute runbook embeddings so a search only needs one embedding call (for the query).

    uv run python scripts/build_embeddings.py
"""
import json

from triage_agent.config import load_dotenv
from triage_agent.retrieval import EMBED_DIM, EMBED_MODEL, VECTORS, gemini_embed, load_runbooks

load_dotenv()
vectors = {d.id: [round(x, 5) for x in gemini_embed(d.title + "\n" + d.text, task="RETRIEVAL_DOCUMENT", timeout=20)]
           for d in load_runbooks()}
VECTORS.write_text(json.dumps({"model": EMBED_MODEL, "dim": EMBED_DIM, "vectors": vectors}))
print(f"wrote {len(vectors)} vectors to {VECTORS}")
