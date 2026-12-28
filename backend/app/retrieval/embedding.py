"""Local CPU encoder. Verify the pinned Hugging Face snapshot before loading anything."""

from hashlib import sha1, sha256
from pathlib import Path

MODEL = "BAAI/bge-small-en-v1.5"
REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
DIRECTORY = Path(__file__).resolve().parents[3] / "models" / REVISION
PREPROCESSING = "v1: whitespace collapse, WordPiece <=350 incl specials, overlap 40, L2 normalized, CPU 2 threads"
# Git blob identifiers for small files, SHA-256 for LFS weights.
FILES = {
    "1_Pooling/config.json": "1da070f0993788c8851a652170ff013aa54dd519",
    "config.json": "3992bf890728a92476c700e6e657fd696eb94160",
    "config_sentence_transformers.json": "dcb0c0d97d09b930d13600b1a773ddb27e441aab",
    "model.safetensors": "3c9f31665447c8911517620762200d2245a2518d6e7208acc78cd9db317e21ad",
    "modules.json": "952a9b81c0bfd99800fabf352f69c7ccd46c5e43",
    "sentence_bert_config.json": "ea85692bff64b0d1917833c31ddbca8ab10f5455",
    "special_tokens_map.json": "a8b3208c2884c4efb86e49300fdd3dc877220cdf",
    "tokenizer.json": "688882a79f44442ddc1f60d70334a7ff5df0fb47",
    "tokenizer_config.json": "37fca74771bc76a8e01178ce3a6055a0995f8093",
    "vocab.txt": "fb140275c155a9c7c5a3b3e0e77a9e839594a938",
}


def verify(name: str, content: bytes) -> None:
    digest = FILES[name]
    actual = (sha256(content).hexdigest() if len(digest) == 64 else
              sha1(f"blob {len(content)}\0".encode() + content).hexdigest())
    if digest != actual:
        raise ValueError("Unexpected BGE model artifact")


def local_encoder():
    for name in FILES:
        verify(name, (DIRECTORY / name).read_bytes())
    import torch
    from sentence_transformers import SentenceTransformer

    torch.set_num_threads(2)
    encoder = SentenceTransformer(str(DIRECTORY), device="cpu", local_files_only=True)
    if encoder.max_seq_length < 350 or encoder.get_sentence_embedding_dimension() != 384:
        raise ValueError("Incompatible encoder")
    return encoder


def split(text: str, tokenizer) -> list[tuple[str, int]]:
    """Cut at word boundaries, balancing long sections to avoid tiny tails."""
    offsets = tokenizer(text, add_special_tokens=False, truncation=False,
                        return_offsets_mapping=True)["offset_mapping"]
    limit = 350 - tokenizer.num_special_tokens_to_add(pair=False)
    result = []
    start = 0
    while start < len(offsets):
        remaining = len(offsets) - start
        end = len(offsets)
        if remaining > limit:
            end = start + min(limit, max(200, (remaining + 40) // 2))
            while end > start and offsets[end][0] == offsets[end-1][1]:
                end -= 1
        if end <= start:
            raise ValueError("Cannot split token sequence")
        chunk = text[offsets[start][0]:offsets[end-1][1]]
        size = len(tokenizer(chunk, truncation=False)["input_ids"])
        if not chunk.strip() or not 1 <= size <= 350:
            raise ValueError("Invalid or oversized encoder input")
        result.append((chunk, size))
        if end == len(offsets):
            break
        following = end - 40
        while following > start and offsets[following][0] == offsets[following-1][1]:
            following -= 1
        if following <= start or end - following > 50:
            raise ValueError("Cannot preserve overlap")
        start = following
    if not result:
        raise ValueError("Empty tokenizer output")
    return result
