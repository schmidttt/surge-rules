"""Required AI rules shared by the generator and repository validator."""

from typing import Iterable, List, Mapping, Tuple


GOOGLE_AI_CORE = {
    "gemini.google.com": ("DOMAIN-SUFFIX",),
    "deepmind.com": ("DOMAIN-SUFFIX",),
    # The API host itself must be listed. A parent suffix is insufficient.
    "generativelanguage.googleapis.com": ("DOMAIN", "DOMAIN-SUFFIX"),
}
AI_CORE = {
    host: ("DOMAIN-SUFFIX",)
    for host in ("openai.com", "chatgpt.com", "anthropic.com", "claude.ai", "perplexity.ai")
}


def missing_core_rules(
    lines: Iterable[str], required: Mapping[str, Tuple[str, ...]]
) -> List[str]:
    present = set(lines)
    return sorted(
        host
        for host, kinds in required.items()
        if not any(f"{kind},{host}" in present for kind in kinds)
    )
