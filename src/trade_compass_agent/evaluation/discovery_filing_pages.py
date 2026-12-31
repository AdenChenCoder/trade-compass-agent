"""Physical pages from the exact public filing identified by a prior issuer check."""
from datetime import datetime
import hashlib
import re

from trade_compass_agent.data import announcements
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import ZONE
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.runtime import pdf_evidence

_PAGE = re.compile(r"(fresh/)?([0-9]{6}\.(?:SH|SZ|BJ))/(pdf/(AN[0-9]{18}))/page/([1-9][0-9]*)")
_VERSION = ("origin", "original_digest", "same_version", "compared_with")


def _parent(match, actions, day):
    prefix, code, tool, _, _ = match.groups()
    primary = code + "/" + tool
    # A failed refresh must also supersede an earlier historical read.
    for a in reversed(actions):
        if (not isinstance(a, dict) or a.get("tool") != "research_data"
                or a.get("key") not in (primary, "fresh/"+primary)):
            continue
        r = a.get("receipt")
        if (a["key"] != (prefix or "") + primary or not isinstance(r, dict)
                or a.get("request_hash") != _hash(["research_data", {"key": a["key"]}, None])
                or r.get("subject") != code or r.get("tool") != tool or r.get("status") != a.get("status")):
            return None
        if a.get("status") == "observed":
            if r.get("origin") or r.get("as_of") != day:
                return None
        elif a.get("status") == "historical":
            if (not isinstance(r.get("as_of"), str) or r["as_of"] >= day or not isinstance(r.get("origin"), str)
                    or not r["origin"].startswith(r["as_of"]+"/") or r.get("original_digest") != r.get("digest")):
                return None
        else:
            return None
        result = r.get("result")
        if (not isinstance(result, dict) or _hash(result) != r.get("digest")
                or not isinstance(result.get("sha256"), str) or not re.fullmatch("[a-f0-9]{64}", result["sha256"])
                or type(result.get("page_count")) is not int or result["page_count"] < 1):
            return None
        return r
    return None


def _number(match, parent):
    # Reject untrusted, arbitrarily long input before integer conversion.
    total = parent["result"]["page_count"]
    if len(match[5]) <= len(str(total)) and int(match[5]) <= total:
        return int(match[5])
    return None


def _version(parent):
    return {name: parent[name] for name in _VERSION if name in parent}


def linked(actions, index, day):
    """Replay linkage for recovery, quotations and notification without fetching any bytes."""
    a = actions[index]
    key = a["key"]
    r = a["receipt"]
    result = r.get("result")
    match = _PAGE.fullmatch(key)
    parent = _parent(match, actions[:index], day) if match else None
    if not parent or not isinstance(result, dict) or not (number := _number(match, parent)):
        return False
    return (a.get("request_hash") == _hash(["research_data", {"key": key}, None])
            and r.get("tool") == match[3] + "/page/" + match[5]
            and r.get("subject") == parent["subject"] and r.get("as_of") == parent["as_of"]
            and a.get("status") == r.get("status") == parent["status"] and _version(r) == _version(parent)
            and result.get("parent_digest") == parent["digest"] and r.get("digest") == _hash(result)
            and result.get("sha256") == parent["result"]["sha256"]
            and result.get("page_count") == parent["result"]["page_count"]
            and result.get("page") == result.get("through") == number
            and isinstance(result.get("excerpt"), str) and result["excerpt"].startswith(f"[第{number}页] "))


class Reader:
    """One verified document in memory per active workspace. No durable copy or ambient file access."""

    def __init__(self):
        self._cached = None
        self._body = None

    def read(self, query, data, day, actions, reuse):
        match = _PAGE.fullmatch(query)
        if not match or match[2] not in data:
            return dict(status="invalid_request")
        parent = _parent(match, actions, day)
        primary = query.rsplit("/page/", 1)[0]
        if parent is None:
            return dict(status="unavailable", gap="unseen_filing", hint="请先核验同版本的公告 " + primary)
        if parent["status"] == "historical" and reuse(primary, data, actions) != parent:
            raise ValueError("续读的历史公告与原始记录不一致。")
        number = _number(match, parent)
        if number is None:
            return dict(status="unavailable", gap="page_out_of_range")
        first = parent["result"]
        if type(first.get("indexed_through")) is int and number <= first["indexed_through"]:
            return dict(status="unavailable", gap="already_indexed", hint="已编入首页及后续段落，请按段号读取。")
        check_execution_active()
        try:
            result = self._extract(match[4], first, number)
        except announcements.AnnouncementGap as exc:
            if exc.reason in ("document_request_failed", "document_cancelled"):
                result = dict(cause=exc.reason)
            else:
                result = dict(gap=exc.reason)
        except TimeoutError:
            result = dict(cause="document_timeout")
        check_execution_active()
        result["parent_digest"] = parent["digest"]
        status = "execution_failed" if "cause" in result else "unavailable" if "gap" in result else parent["status"]
        return dict(subject=match[2], tool=match[3]+"/page/"+match[5], source=parent.get("source", match[3]),
                    as_of=parent["as_of"], status=status, captured=datetime.now(ZONE).isoformat(),
                    result=result, digest=_hash(result), **_version(parent))

    def _extract(self, article, first, number):
        expected = first["sha256"]
        if self._cached != (article, expected):
            body = announcements.read_announcement_pdf(article, for_bounded_parser=True, public_filing=True)
            if hashlib.sha256(body).hexdigest() != expected:
                return dict(gap="document_version_changed")
            self._body, self._cached = body, (article, expected)
        parsed = pdf_evidence.extract_pdf(self._body, public_filing=True, page_number=number)
        if parsed["status"] == "unavailable":
            for reason in parsed["limitations"]:
                if reason in ("parser_timeout", "parser_failed", "parser_input_mismatch"):
                    return dict(cause=reason)
            return dict(gap=next(iter(parsed["limitations"]), "no_extractable_text"))
        pages = parsed["pages"]
        if (parsed["sha256"] != expected or parsed["page_count"] != first["page_count"]
                or len(pages) != 1 or pages[0]["page"] != number):
            return dict(cause="parser_input_mismatch")
        return dict(sha256=expected, page=number, through=number, page_count=first["page_count"],
                    excerpt=f"[第{number}页] " + pages[0]["text"], limitations=parsed["limitations"], truncated=True)
