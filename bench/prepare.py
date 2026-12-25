"""Download the benchmark corpus and embed it once into bench/cache."""

import json
from pathlib import Path

import numpy as np
import torch
from datasets import load_dataset
from sentence_transformers import SentenceTransformer

CACHE = Path(__file__).parent / "cache"
MODEL = "sentence-transformers/all-MiniLM-L6-v2"
CHUNKS, QUERIES = 100_000, 200


def first_texts(config: str, count: int) -> list[str]:
    rows = load_dataset("BeIR/nq", config, split=config, streaming=True).take(count)
    return [row["text"] for row in rows]


def main() -> None:
    CACHE.mkdir(exist_ok=True)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = SentenceTransformer(MODEL, device=device)
    for config, count in (("queries", QUERIES), ("corpus", CHUNKS)):
        texts = first_texts(config, count)
        (CACHE / f"{config}.json").write_text(json.dumps(texts), encoding="utf-8")
        if (CACHE / f"{config}.npy").exists():
            continue
        vectors = model.encode(texts, batch_size=256, normalize_embeddings=True, show_progress_bar=False)
        np.save(CACHE / f"{config}.npy", np.asarray(vectors, dtype=np.float32))
        print(f"{config}: {len(texts)} embedded on {device}", flush=True)


if __name__ == "__main__":
    main()
