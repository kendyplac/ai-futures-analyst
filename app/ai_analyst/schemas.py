"""Output schemas of the AI analyst (Stage 10): what the model must return, validated twice - by the provider's
structured-output mode (the JSON schema sent with the request) and again here with Pydantic (lengths, counts and
enumerations the provider does not enforce).

There is deliberately no field for an order, an entry, a stop, a target, a position size, a probability or a
price direction: the schema cannot carry a trade instruction, and the content guard (``guard.py``) rejects one
written into free text. News directions stay with the deterministic Stage 8 rules; the model does not assign them.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.news.analysis import CATEGORIES as NEWS_CATEGORIES

LEVELS = ("low", "medium", "high")
COMPONENTS = ("funding", "open_interest", "long_short", "liquidations", "price", "news", "macro")

Level = Literal["low", "medium", "high"]
NewsCategory = Literal[*NEWS_CATEGORIES]
Component = Literal[*COMPONENTS]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssetMention(_Strict):
    symbol: str = Field(max_length=20, description="Ticker of a crypto asset the text itself names, upper case "
                                                   "(e.g. BTC). Never an asset the text does not name.")
    evidence: str = Field(max_length=200, description="The exact words copied from the title or summary that name "
                                                      "the asset.")


class NewsClassificationOutput(_Strict):
    category: NewsCategory = Field(description="The one category that best describes the event.")
    importance: Level = Field(description="How much attention the event is likely to draw across crypto markets "
                                          "(qualitative; not a probability).")
    market_wide: bool = Field(description="True when the event concerns the crypto market as a whole (regulation, "
                                          "macro policy, exchange-wide operations) rather than named assets.")
    assets: list[AssetMention] = Field(max_length=10, description="Crypto assets named in the text; empty if none.")
    summary: str = Field(max_length=400, description="One neutral sentence stating what happened. No advice, no "
                                                     "prediction.")
    confidence: Level = Field(description="Your own confidence in this classification (qualitative; not a "
                                          "probability).")


class Observation(_Strict):
    component: Component = Field(description="The input component the observation is about.")
    statement: str = Field(max_length=400, description="A factual, descriptive statement drawn from the input "
                                                       "values. No advice, no prediction.")
    evidence: list[str] = Field(max_length=6, description="Paths of the input values the statement relies on, "
                                                          "e.g. components.funding.results.24h.status.")


class CommentaryOutput(_Strict):
    headline: str = Field(max_length=200, description="One descriptive line.")
    summary: str = Field(max_length=1500, description="A short descriptive summary of the inputs. No advice, no "
                                                      "price direction, no probability.")
    observations: list[Observation] = Field(max_length=12)
    event_risks: list[str] = Field(max_length=8, description="Scheduled or reported events in the input that may "
                                                             "draw attention; empty if none.")
    data_gaps: list[str] = Field(max_length=10, description="Inputs that are missing, stale or not OK.")
    confidence: Level = Field(description="Your own confidence that the summary reflects the inputs (qualitative; "
                                          "not a probability).")
