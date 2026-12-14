"""Actual stdlib BM25F and rank fusion; no inference or external I/O."""

import math
import re
import unicodedata
from collections import Counter

CONFIG = {
    "tokenizer": "nfc-casefold-word-hangul23-v1",
    "weights": {"name": 3, "description": 2, "body": 1},
    "k1": 1.2,
    "b": 0.75,
    "top_k_per_path": 3,
    "candidate_cap": 6,
    "rrf_k": 60,
}


def tokens(text):
    terms = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", text).casefold())
    result = ["w:" + t for t in terms]
    for word in re.findall(r"[가-힣]+", unicodedata.normalize("NFC", text)):
        for n in (2, 3):
            result.extend("ko" + str(n) + ":" + word[i : i + n] for i in range(len(word) - n + 1))
    return result


def text_for_embedding(doc):
    return "\n".join(doc[f] for f in ("name", "description", "body"))


class BM25F:
    def __init__(self, docs):
        self.docs = {d["id"]: d for d in docs}
        self.tf = {}
        self.length = {}
        self.df = Counter()
        for d in docs:
            self.tf[d["id"]] = {f: Counter(tokens(d[f])) for f in CONFIG["weights"]}
            self.length[d["id"]] = {f: sum(c.values()) for f, c in self.tf[d["id"]].items()}
            all_terms = set().union(*(set(c) for c in self.tf[d["id"]].values()))
            self.df.update(all_terms)
        self.avg = {
            f: sum(v[f] for v in self.length.values()) / len(docs) if docs else 0
            for f in CONFIG["weights"]
        }

    def scores(self, query):
        terms = set(tokens(text_for_embedding(query)))
        n = len(self.docs)
        out = {}
        for key in self.docs:
            score = 0.0
            for term in terms:
                tf = 0.0
                for f, w in CONFIG["weights"].items():
                    denom = 1 - CONFIG["b"] + CONFIG["b"] * self.length[key][f] / (self.avg[f] or 1)
                    tf += w * self.tf[key][f][term] / denom
                if tf:
                    idf = math.log(1 + (n - self.df[term] + 0.5) / (self.df[term] + 0.5))
                    score += idf * (CONFIG["k1"] + 1) * tf / (CONFIG["k1"] + tf)
            out[key] = score
        return out


def normalize(vector):
    if not vector or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector):
        raise ValueError("Invalid vector")
    norm = math.sqrt(sum(x * x for x in vector))
    if not norm or not math.isfinite(norm):
        raise ValueError("Zero vector")
    return [x / norm for x in vector]


def cosine(a, b):
    if len(a) != len(b):
        raise ValueError("Dimension mismatch")
    return sum(x * y for x, y in zip(a, b, strict=True))


def rankings(lexical, semantic, allowed):
    left = sorted(
        [(k, v) for k, v in lexical.items() if k in allowed and v > 0], key=lambda x: (-x[1], x[0])
    )
    right = sorted(
        [(k, v) for k, v in semantic.items() if k in allowed], key=lambda x: (-x[1], x[0])
    )
    fused = {}
    for channel, ordered in [("keyword", left), ("embedding", right)]:
        for rank, (key, score) in enumerate(ordered[: CONFIG["top_k_per_path"]], 1):
            row = fused.setdefault(key, {"id": key, "fusion_score": 0.0, "channels": {}})
            row["fusion_score"] += 1 / (CONFIG["rrf_k"] + rank)
            row["channels"][channel] = {"rank": rank, "raw_score": score}
    hybrid = sorted(fused.values(), key=lambda r: (-r["fusion_score"], r["id"]))[
        : CONFIG["candidate_cap"]
    ]
    return {
        "keyword": [k for k, v in left[:6]],
        "embedding": [k for k, v in right[:6]],
        "hybrid": [r["id"] for r in hybrid],
        "hybrid_evidence": hybrid,
        "keyword_full": left,
        "embedding_full": right,
    }


def metrics(selected, gold, k=6):
    positives = {key for key, grade in gold.items() if grade > 0}
    hits = [key in positives for key in selected]
    dcg = sum(
        (2 ** gold.get(key, 0) - 1) / math.log2(rank + 1) for rank, key in enumerate(selected, 1)
    )
    ideal = sum(
        (2**g - 1) / math.log2(rank + 1)
        for rank, g in enumerate(sorted(gold.values(), reverse=True)[:k], 1)
    )
    return {
        "recall_at_6": sum(hits) / len(positives) if positives else None,
        "precision_at_6": sum(hits) / k,
        "mrr": next((1 / r for r, v in enumerate(hits, 1) if v), 0.0),
        "ndcg_at_6": dcg / ideal if ideal else None,
        "relevant_count": len(positives),
        "candidate_count": len(selected),
        "missing_positive_ids": sorted(positives - set(selected)),
    }
