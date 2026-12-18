"""固定 CPU Cross-Encoder；query 不截断，候选块按 token 窗口有界评分。"""

from collections.abc import Iterator
from dataclasses import dataclass
import os
from typing import Any

from app.modules.knowledge.domain.rerank_contract import (
    INFERENCE_THREADS,
    MAX_BATCH_PAIRS,
    MAX_BATCH_TOKENS,
    MAX_DOCUMENT_TOKENS,
    MAX_PAIR_TOKENS,
)
from app.modules.knowledge.domain.vector_contract import VectorError
from services.knowledge_embedding.online_queue import InferenceDeadline
from services.knowledge_reranker.model_files import MODEL_DIR, verify


@dataclass(repr=False)
class PreparedPairs:
    inputs: list[list[int]]
    truncated: list[bool]


def pair_ids(tokenizer: Any, query: list[int], document: list[int]) -> list[int]:
    # The pinned XLM-R tokenizer uses <s> A </s></s> B </s>.
    # Its current Transformers runtime no longer exposes the legacy build_inputs helper.
    return [
        tokenizer.cls_token_id,
        *query,
        tokenizer.sep_token_id,
        tokenizer.sep_token_id,
        *document,
        tokenizer.sep_token_id,
    ]


def window(blocks: list[list[int]], budget: int, separator: int) -> tuple[list[int], bool]:
    available = budget - (len(blocks) - 1)
    if available < len(blocks) or any(not block for block in blocks):
        raise VectorError("knowledge_rerank_input_limit")
    counts = [
        min(len(block), available // len(blocks) + int(i < available % len(blocks)))
        for i, block in enumerate(blocks)
    ]
    remaining = available - sum(counts)
    for i, block in enumerate(blocks):
        extra = min(remaining, len(block) - counts[i])
        counts[i] += extra
        remaining -= extra
    ids: list[int] = []
    for i, (block, count) in enumerate(zip(blocks, counts, strict=True)):
        if i:
            ids.append(separator)
        ids.extend(block[:count])
    return ids, any(count < len(block) for block, count in zip(blocks, counts, strict=True))


def prepare_pairs(
    tokenizer: Any, query: str, documents: list[list[str]], deadline: InferenceDeadline
) -> PreparedPairs:
    deadline.check()
    query_ids = tokenizer.encode(query, add_special_tokens=False, truncation=False, verbose=False)
    remaining = MAX_PAIR_TOKENS - len(query_ids) - tokenizer.num_special_tokens_to_add(pair=True)
    if not query_ids or remaining < 1:
        raise VectorError("knowledge_rerank_input_limit")
    inputs, truncated = [], []
    for blocks in documents:
        deadline.check()
        tokens = [
            tokenizer.encode(block, add_special_tokens=False, truncation=False, verbose=False)
            for block in blocks
        ]
        document, cropped = window(
            tokens, min(MAX_DOCUMENT_TOKENS, remaining), tokenizer.sep_token_id
        )
        pair = pair_ids(tokenizer, query_ids, document)
        if not 1 <= len(pair) <= MAX_PAIR_TOKENS:
            raise VectorError("knowledge_rerank_input_limit")
        inputs.append(pair)
        truncated.append(cropped)
    deadline.check()
    return PreparedPairs(inputs, truncated)


def _initial_batches(inputs: list[list[int]]) -> Iterator[list[list[int]]]:
    batch: list[list[int]] = []
    for pair in inputs:
        # Padding 也占用真实计算/内存预算。
        longest = max(map(len, batch), default=0)
        padded = max(longest, len(pair)) * (len(batch) + 1)
        # 输入已按长度降序排列。较短的尾部另起一批，避免在每层为大量填充位置做计算。
        # 短文本差异小时保留合批，减少重复调用模型的开销。
        split_tail = longest - len(pair) >= 64 and len(pair) * 5 < longest * 4
        if batch and (len(batch) >= MAX_BATCH_PAIRS or padded > MAX_BATCH_TOKENS or split_tail):
            yield batch
            batch = []
        batch.append(pair)
    if batch:
        yield batch


def _padded(batch: list[list[int]]) -> int:
    return len(batch) * max(map(len, batch))


def microbatches(inputs: list[list[int]]) -> Iterator[list[list[int]]]:
    """相邻两批仅移动分界，不改变顺序、批次数或预算。"""
    batches = list(_initial_batches(inputs))
    for pos in range(len(batches) - 1):
        left, right = batches[pos : pos + 2]
        pairs = left + right
        best = _padded(left) + _padded(right)
        for cut in range(
            max(1, len(pairs) - MAX_BATCH_PAIRS), min(len(pairs), MAX_BATCH_PAIRS + 1)
        ):
            a, b = pairs[:cut], pairs[cut:]
            x, y = _padded(a), _padded(b)
            if max(x, y) <= MAX_BATCH_TOKENS and x + y < best:
                batches[pos : pos + 2] = [a, b]
                best = x + y
    yield from batches


class RerankerEngine:
    def __init__(self) -> None:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
        verify()
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        torch.set_num_threads(INFERENCE_THREADS)
        torch.set_num_interop_threads(1)
        self.tokenizer = AutoTokenizer.from_pretrained(
            str(MODEL_DIR), local_files_only=True, trust_remote_code=False
        )
        expected = self.tokenizer("query", "document", truncation=False)["input_ids"]
        actual = pair_ids(
            self.tokenizer,
            self.tokenizer.encode("query", add_special_tokens=False),
            self.tokenizer.encode("document", add_special_tokens=False),
        )
        if self.tokenizer.num_special_tokens_to_add(pair=True) != 4 or actual != expected:
            raise VectorError("knowledge_rerank_profile_mismatch")
        self.model = AutoModelForSequenceClassification.from_pretrained(
            str(MODEL_DIR),
            local_files_only=True,
            trust_remote_code=False,
            use_safetensors=True,
            weights_only=True,
            dtype=torch.float32,
        ).to("cpu")
        self.model.eval()
        if self.model.config.num_labels != 1:
            raise VectorError("knowledge_rerank_profile_mismatch")

    def rank(
        self, query: str, documents: list[list[str]], deadline: InferenceDeadline
    ) -> dict[str, Any]:
        import torch

        prepared = prepare_pairs(self.tokenizer, query, documents, deadline)
        ordered = sorted(enumerate(prepared.inputs), key=lambda item: (-len(item[1]), item[0]))
        scores: list[float] = [0.0] * len(ordered)
        offset = 0
        # FP32 在不同批次形状甚至不同行位置可有微小差异，逐行去重会改变排名。
        # 只在本次请求内重用完整、同序、同形的评分批次。重复项保留原分界。
        cache: dict[tuple[tuple[int, ...], ...], list[float]] = {}
        pairs = [ids for _, ids in ordered]
        repeated = len(set(map(tuple, pairs))) < len(pairs)
        batches = _initial_batches(pairs) if repeated else microbatches(pairs)
        for batch in batches:
            deadline.check()
            key = tuple(map(tuple, batch))
            if key not in cache:
                encoded = self.tokenizer.pad(
                    [{"input_ids": ids, "attention_mask": [1] * len(ids)} for ids in batch],
                    padding=True,
                    return_tensors="pt",
                )
                with torch.inference_mode():
                    logits = self.model(**encoded).logits.reshape(-1).float().tolist()
                cache[key] = logits
            logits = cache[key]
            deadline.check()
            for (position, _), score in zip(
                ordered[offset : offset + len(batch)], logits, strict=True
            ):
                scores[position] = score
            offset += len(batch)
        return {
            "scores": scores,
            "token_counts": [len(ids) for ids in prepared.inputs],
            "truncated": prepared.truncated,
        }
