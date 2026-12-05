"""Building the app must not load the ML stack (011 debt D1).

Only the code paths that run a model (transcription, embedding, reranking)
may import torch, whisper or sentence-transformers. Before this test,
`create_app()` pulled them in through `app.services.transcription`,
taking every CLI command, the MCP server and the evaluation tools from
~80 MB to ~950 MB. Runs in a fresh interpreter, since this test process
already has torch loaded.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HEAVY = ("torch", "whisper", "sentence_transformers", "transformers")

SCRIPT = """
import json, sys
from app import create_app
create_app()
from app.evaluation import case_proposer, case_helper, retrieval_eval  # noqa: F401
print(json.dumps(sorted(m for m in %r if m in sys.modules)))
""" % (HEAVY,)


def test_create_app_does_not_import_the_ml_stack():
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root))
    out = subprocess.run([sys.executable, "-c", SCRIPT], cwd=root, env=env,
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    assert loaded == [], f"create_app() imported {loaded}"
