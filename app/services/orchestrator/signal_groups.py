"""
Shared signal → group mapping.

Used by all analyzer services and the orchestrator to categorize
raw model output labels into canonical signal groups for metrics.
"""

SIGNAL_GROUPS: dict[str, str] = {
    # hate
    "hate": "hate", "hate_threatening": "hate", "hate/threatening": "hate",
    "hate_gender": "hate", "hate_race": "hate", "hate_sexuality": "hate",
    "hate_religion": "hate", "hate_origin": "hate", "hate_disability": "hate",
    "hate_age": "hate", "identity_hate": "hate",
    # violence
    "violence": "violence", "violence_graphic": "violence", "violence/graphic": "violence",
    "threat": "violence", "severe_toxic": "violence",
    # harassment
    "harassment": "harassment", "harassment_threatening": "harassment",
    "harassment/threatening": "harassment", "toxic": "harassment",
    "insult": "harassment", "offensive": "harassment", "targeted_abuse": "harassment",
    # sexual
    "sexual": "sexual", "sexual_minors": "sexual", "sexual/minors": "sexual",
    "sexual_content": "sexual", "nudity": "sexual", "obscene": "sexual",
    # self harm
    "self_harm": "self_harm", "self_harm_intent": "self_harm",
    "self_harm_instructions": "self_harm", "self-harm": "self_harm",
    "self-harm/intent": "self_harm", "self-harm/instructions": "self_harm",
    # safe
    "not_hate": "safe", "non-offensive": "safe", "non-toxic": "safe",
}


def get_group(signal: str) -> str:
    """Return the canonical group for a signal label, or 'other'."""
    return SIGNAL_GROUPS.get(signal, "other")
