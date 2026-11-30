"""Event risk windows (Stage 9). Pure: no I/O. Checkpoint A holds the window settings; the scoring is added on top.

A window is "before,during,after" in minutes around an event's scheduled time T:
  pre    [T - before, T)
  during [T, T + during)
  post   [T + during, T + during + after)
Each importance has a default window (``AFA_MACRO_WINDOW_<IMPORTANCE>``); ``AFA_MACRO_WINDOW_OVERRIDES`` maps a
canonical event name to its own window (e.g. the FOMC meeting).
"""

from dataclasses import dataclass

MAX_WINDOW_MINUTES = 10_080  # one week


@dataclass(frozen=True, slots=True)
class Window:
    before: int
    during: int
    after: int

    def as_dict(self) -> dict[str, int]:
        return {"before_minutes": self.before, "during_minutes": self.during, "after_minutes": self.after}


def parse_window(text: str) -> Window:
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"window {text!r} must be 'before,during,after' in whole minutes")
    before, during, after = (int(p) for p in parts)
    if max(before, during, after) > MAX_WINDOW_MINUTES or during < 1:
        raise ValueError(f"window {text!r}: each part 0..{MAX_WINDOW_MINUTES}, during >= 1")
    return Window(before, during, after)
