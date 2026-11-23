"""Chinese lexical normalization and reciprocal rank fusion."""
from itertools import islice
import logging
import re

import jieba


jieba.setLogLevel(logging.WARNING)
CHINESE = re.compile(r"[\u3400-\u9fff]+")
CHINESE_STOP = frozenset("的 了 吗 呢 给 我 请 想 看 看看 说 怎么 如何 是 有 哪些 介绍 一下 帮 帮我 什么".split())


def segmented(text: str) -> str:
    return CHINESE.sub(lambda match: " " + " ".join(jieba.cut_for_search(match[0], HMM=False)) + " ", text)


def chinese_terms(text: str) -> list[str]:
    words = (token for token in CHINESE.findall(segmented(text)) if token not in CHINESE_STOP and len(token) > 1)
    return list(islice(dict.fromkeys(words), 20))


def reciprocal_rank(*rankings: list[dict]) -> list[dict]:
    scores, records = {}, {}
    for ranking in rankings:
        for position, article in enumerate(ranking, start=1):
            key = article["id"]
            records.setdefault(key, article)
            scores[key] = scores.get(key, 0.0) + 1 / (60 + position)
    ranked_ids = sorted(scores, key=scores.__getitem__, reverse=True)
    return [records[key] for key in ranked_ids]
