#!/usr/bin/python
# -*- coding: utf-8 -*-

from collections import Counter
import json
import math
import os
import re
import unicodedata

from agent_backend import AgentError, request, selected_provider

llm_model = "gpt-4-0613"
embedding_model = "text-embedding-ada-002"

# Embedding
def get_embedding(text_input: str):
    if selected_provider() != "openai":
        raise AgentError("Embedding API is available only in explicit legacy OpenAI mode.")
    import openai
    response  = openai.Embedding.create(
                    input = text_input.replace("\n", " "),   # 入力文章
                    model = embedding_model,        # GPTモデル
                 )
    
    # 出力結果取得
    embeddings = response['data'][0]['embedding']
    
    return embeddings


def _character_ngrams(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = re.sub(r"\s+", "", normalized)
    return Counter(
        normalized[i:i + size]
        for size in (1, 2, 3)
        for i in range(len(normalized) - size + 1)
    )


def _cosine(a, b):
    dot = sum(value * b.get(key, 0) for key, value in a.items())
    norm_a = math.sqrt(sum(value * value for value in a.values()))
    norm_b = math.sqrt(sum(value * value for value in b.values()))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def get_score(text1: str, text2: str):
    provider = selected_provider()
    if provider == "openai":
        from openai.embeddings_utils import cosine_similarity
        return cosine_similarity(get_embedding(text1), get_embedding(text2))
    mode = os.environ.get("APPLAUD_SIMILARITY", "local")
    if mode == "local":
        return _cosine(_character_ngrams(text1), _character_ngrams(text2))
    if mode != "agent":
        raise AgentError("APPLAUD_SIMILARITY must be local or agent.")
    schema = {
        "type": "object", "properties": {"score": {"type": "number"}},
        "required": ["score"], "additionalProperties": False,
    }
    prompt = (
        "Measure semantic relevance between the two texts from 0 (unrelated) "
        "to 1 (same meaning). Return JSON with a numeric score.\n"
        + json.dumps({"query": text1, "candidate": text2}, ensure_ascii=False)
    )
    score = json.loads(request(prompt, provider=provider, schema=schema))["score"]
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
        raise AgentError("The agent returned an invalid similarity score.")
    return float(score)


def get_tokenlen(data: str):
    try:
        import tiktoken
    except ImportError:
        # UTF-8 byte length is a conservative upper bound without a tokenizer.
        return len(data.encode("utf-8"))
    encoding = tiktoken.get_encoding("cl100k_base")
    return len(encoding.encode(data, disallowed_special=()))
