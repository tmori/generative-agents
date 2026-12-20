"""Place the themes of a purpose in 3D so that similar themes sit close together.

No AI and no randomness: the similarity is computed from the store, and the
coordinates come from classical multidimensional scaling (MDS) with a fixed
power iteration, so the same store always gives the same picture.

Similarity of two themes (0..1) is a weighted sum of
  * shared evidence  - Jaccard index of the fact IDs behind their KnownInfos
  * similar wording  - cosine of character bigrams of their KnownInfo texts
  * a Relation       - 1 if either theme names the other
  * same materials   - cosine of how many of their facts come from each source
"""

from collections import Counter
import math

WEIGHTS = {"facts": 0.4, "text": 0.3, "relation": 0.2, "sources": 0.1}
NEIGHBOURS = 3


def _bigrams(text):
    text = "".join(ch for ch in text if not ch.isspace())
    return Counter(text[i:i + 2] for i in range(len(text) - 1))


def _cosine(a, b):
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    return dot / math.sqrt(sum(v * v for v in a.values()) * sum(v * v for v in b.values()))


def _jaccard(a, b):
    return len(a & b) / len(a | b) if a | b else 0.0


def similarity(terms, facts):
    """Return (matrix, parts) for the given Term objects."""
    fact_sets = [set(fid for k in t.known for fid in k.fact_ids if fid in facts) for t in terms]
    texts = [_bigrams(" ".join(k.text for k in t.known) or t.name) for t in terms]
    sources = [Counter(facts[fid]["source"] for fid in s) for s in fact_sets]
    names = [t.name for t in terms]
    related = set()
    for t in terms:
        for r in t.relations:
            related.add(frozenset((t.name, r["Term"])))
    n = len(terms)
    sim = [[1.0] * n for _ in range(n)]
    parts = {}
    for i in range(n):
        for j in range(i + 1, n):
            p = {"facts": _jaccard(fact_sets[i], fact_sets[j]),
                 "text": _cosine(texts[i], texts[j]),
                 "relation": 1.0 if frozenset((names[i], names[j])) in related else 0.0,
                 "sources": _cosine(sources[i], sources[j])}
            s = sum(WEIGHTS[k] * v for k, v in p.items())
            sim[i][j] = sim[j][i] = s
            p["shared"] = len(fact_sets[i] & fact_sets[j])
            parts[(i, j)] = p
    return sim, parts


def _top_eigen(matrix, count, iterations=300):
    """Largest eigenpairs of a symmetric matrix by power iteration with deflation."""
    n = len(matrix)
    m = [row[:] for row in matrix]
    pairs = []
    for c in range(count):
        v = [1.0 + ((i * 7 + c * 13) % 11) / 10 for i in range(n)]   # fixed start vector
        lam = 0.0
        for _ in range(iterations):
            w = [sum(m[i][j] * v[j] for j in range(n)) for i in range(n)]
            norm = math.sqrt(sum(x * x for x in w))
            if norm < 1e-12:
                break
            v = [x / norm for x in w]
            lam = sum(v[i] * sum(m[i][j] * v[j] for j in range(n)) for i in range(n))
        if lam <= 1e-9:
            pairs.append((0.0, [0.0] * n))
            continue
        # fix the sign so the picture does not flip between runs
        k = max(range(n), key=lambda i: abs(v[i]))
        if v[k] < 0:
            v = [-x for x in v]
        pairs.append((lam, v))
        for i in range(n):
            for j in range(n):
                m[i][j] -= lam * v[i] * v[j]
    return pairs


def coordinates(sim):
    """Classical MDS of distance = 1 - similarity into 3 dimensions, scaled to radius 1."""
    n = len(sim)
    if n == 0:
        return []
    if n == 1:
        return [[0.0, 0.0, 0.0]]
    d2 = [[(1 - sim[i][j]) ** 2 for j in range(n)] for i in range(n)]
    row = [sum(r) / n for r in d2]
    total = sum(row) / n
    b = [[-0.5 * (d2[i][j] - row[i] - row[j] + total) for j in range(n)] for i in range(n)]
    pairs = _top_eigen(b, 3)
    pts = [[pairs[a][1][i] * math.sqrt(pairs[a][0]) for a in range(3)] for i in range(n)]
    radius = max(math.sqrt(sum(x * x for x in p)) for p in pts) or 1.0
    return [[round(x / radius, 4) for x in p] for p in pts]


def build(store):
    """{purpose: {"names": [...], "xyz": [[x,y,z]...], "neighbours": {name: [...]}}}"""
    out = {}
    for purpose in store.all_purposes():
        terms = sorted((t for t in store.terms.values() if t.purpose == purpose), key=lambda t: t.name.lower())
        sim, parts = similarity(terms, store.facts)
        xyz = coordinates(sim)
        neighbours = {}
        for i, t in enumerate(terms):
            ranked = sorted((j for j in range(len(terms)) if j != i), key=lambda j: (-sim[i][j], terms[j].name))
            neighbours[t.name] = [{
                "term": terms[j].name, "similarity": round(sim[i][j], 3),
                **{k: round(v, 3) if isinstance(v, float) else v
                   for k, v in parts[(min(i, j), max(i, j))].items()},
            } for j in ranked[:NEIGHBOURS] if sim[i][j] > 0]
        out[purpose] = {"names": [t.name for t in terms], "xyz": xyz, "neighbours": neighbours,
                        "weights": WEIGHTS}
    return out
