"""Turns text into vectors for memory search, on this machine: no text leaves it.

An open model (nomic-embed-text v1.5, Apache 2.0, about 130 MB, fetched once) run on the CPU.
It took the place of Google's embedding API, which was sent every stored fact and every
message searched on. On 72 questions over look-alike facts it put the right one in the top
five 71 times, the API 60 (ADR 0016).

Vectors from different models can't be compared, so a change of model needs a new NAME:
memory.py keeps each model's vectors in their own collection and re-embeds into it once.
"""
import threading

NAME = "nomic-v1.5"
_REPO = "nomic-ai/nomic-embed-text-v1.5"
_REVISION = "e9b6763023c676ca8431644204f50c2b100d9aab"       # pinned: the file that was measured
_MODEL_FILE = "onnx/model_quantized.onnx"
_BATCH = 16
_MAX_TOKENS = 1024

_lock = threading.Lock()
_loaded = None


def _file(name: str) -> str:
    from huggingface_hub import hf_hub_download
    try:                                     # already here: don't call out to ask
        return hf_hub_download(_REPO, name, revision=_REVISION, local_files_only=True)
    except Exception:
        return hf_hub_download(_REPO, name, revision=_REVISION)


def _load():
    global _loaded
    with _lock:
        if _loaded is None:
            import onnxruntime
            from tokenizers import Tokenizer
            tokenizer = Tokenizer.from_file(_file("tokenizer.json"))
            tokenizer.enable_truncation(_MAX_TOKENS)
            tokenizer.enable_padding()
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = 2
            options.enable_cpu_mem_arena = False     # give memory back after a big batch
            _loaded = tokenizer, onnxruntime.InferenceSession(
                _file(_MODEL_FILE), options, providers=["CPUExecutionProvider"])
        return _loaded


def _embed(texts: list) -> list:
    import numpy as np
    tokenizer, session = _load()
    out = []
    for i in range(0, len(texts), _BATCH):
        encoded = tokenizer.encode_batch(texts[i:i + _BATCH])
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        hidden = session.run(None, {"input_ids": ids, "attention_mask": mask,
                                    "token_type_ids": np.zeros_like(ids)})[0]
        mean = (hidden * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
        out += (mean / np.linalg.norm(mean, axis=1, keepdims=True)).tolist()
    return out


class LocalEmbeddings:
    """The two calls memory.py makes. The model was trained with these prefixes."""

    def embed_query(self, text: str) -> list:
        return _embed([f"search_query: {text}"])[0]

    def embed_documents(self, texts: list) -> list:
        return _embed([f"search_document: {t}" for t in texts])
