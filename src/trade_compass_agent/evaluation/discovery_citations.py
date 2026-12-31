"""A filing excerpt is traceable to a read, not verification of the model's interpretation."""
from pydantic import BaseModel, ConfigDict, ValidationError

from trade_compass_agent.evaluation import discovery_filing_pages as pages
from trade_compass_agent.evaluation.agent_research import _hash


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1)
    claim: str
    key: str
    quote: str


def bind(citation, day, actions, subjects=None):
    for index, action in enumerate(actions):
        if (not isinstance(action, dict) or action.get("tool") != "research_data" or action.get("key") != citation.key
                or not isinstance(action.get("receipt"), dict)):
            continue
        r = action["receipt"]
        code, _, tool = citation.key.removeprefix("fresh/").partition("/")
        status, observed = r.get("status"), r.get("as_of")
        result = r.get("result") or {}
        if ((subjects is not None and code not in subjects) or r.get("subject") != code
                or not isinstance(result, dict) or not tool.startswith("pdf/")
                or r.get("tool") != tool or action.get("status") != status or not isinstance(observed, str)
                or not ((status == "observed" and observed == day and not r.get("origin"))
                        or (status == "historical" and observed < day and isinstance(r.get("origin"), str)
                            and r["origin"].startswith(observed + "/")))
                or r.get("digest") != _hash(result)):
            continue
        if "/page/" in tool and not pages.linked(actions, index, day):
            continue
        if not isinstance(result.get("excerpt"), str):
            continue
        excerpt = " ".join(result["excerpt"].split())
        quote = " ".join(citation.quote.split())
        if quote in excerpt:
            return dict(claim=citation.claim, quote=quote, key=citation.key, subject=code, as_of=observed,
                        reused=status == "historical" or bool(r.get("same_version")), digest=r["digest"], index=index)
    return None


def verified(note, report, subjects=None):
    """Never return stale excerpts after the receipt, key, quotation or attribution changes."""
    sources = []
    for ref in note.get("citations", []):
        try:
            citation = Citation(**{k: ref[k] for k in ("claim", "key", "quote")})
        except (KeyError, TypeError, ValidationError):
            continue
        if bind(citation, report["day"], report.get("actions", []), subjects) == ref:
            result = report["actions"][ref["index"]]["receipt"]["result"]
            sources.append(dict(ref, excerpt=result["excerpt"], page=result.get("page"),
                                through=result.get("through")))
    return sources
