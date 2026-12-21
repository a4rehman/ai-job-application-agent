from typing import List, Optional
from pydantic import BaseModel


class OnboardingStep(BaseModel):
    id: str
    title: str
    hint: str
    action: str
    tab: str
    done: bool


class OnboardingStatusResponse(BaseModel):
    steps: List[OnboardingStep]
    completed: int
    total: int
    next_step: Optional[str] = None
    is_complete: bool
