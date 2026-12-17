"""Tests never call an LLM provider or Langfuse unless marked live."""

import os

os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
