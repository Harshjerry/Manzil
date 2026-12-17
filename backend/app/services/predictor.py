"""Baseline verdict rules. Replace predict() with the prediction engine later."""


def predict(margin: int, uncertainty: int, has_live: bool, departed: bool) -> str:
    if departed or margin < -uncertainty:
        return "missed"
    if not has_live:
        return "missed" if margin < 0 else "at_risk" if margin < 15 else "scheduled"
    if margin < uncertainty:
        return "at_risk"
    return "tight" if margin < uncertainty + 15 else "safe"
