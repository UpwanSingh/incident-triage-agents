import os

os.environ["EMBEDDINGS"] = "0"  # tests never call the embedding API; hybrid search is tested with a fake embedder

import pytest  # noqa: E402

from triage_agent.agents.mock_rules import MOCK_HANDLERS
from triage_agent.llm import LLM, MockProvider
from triage_agent.orchestrator import Orchestrator
from triage_agent.store import Store

LOG = """2026-12-09T14:02:11Z service=checkout-api level=error err="FATAL: sorry, too many connections for role app"
2026-12-09T14:02:12Z service=checkout-api level=warn msg="connection pool exhausted (20/20 in use)"
"""


@pytest.fixture
def make():
    def _make(handlers=None, providers=None, **kw):
        provider = MockProvider({**MOCK_HANDLERS, **(handlers or {})})
        llm = LLM(providers or [provider], sleep=lambda s: None)
        return Orchestrator(llm, Store(), **kw), provider

    return _make
