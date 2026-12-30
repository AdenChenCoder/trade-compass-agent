"""Tests for search tools (stock news, announcements, web search, flash, hot, lhb, concepts, xueqiu, activity, industry, research, recommend, x)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from trade_compass_agent.runtime.tools.search import (
    tool_search_announcements,
    tool_search_concept_boards,
    tool_search_hot_stocks,
    tool_search_industry_boards,
    tool_search_institute_recommend,
    tool_search_lhb,
    tool_search_market_activity,
    tool_search_market_flash,
    tool_search_research_reports,
    tool_search_stock_news,
    tool_search_x,
    tool_search_xueqiu_hot,
    tool_web_search,
)
from trade_compass_agent.runtime.tools.batch import tool_batch_search_news


@pytest.fixture
def stack():
    from trade_compass_agent.runtime.market_stack import MarketStack

    return MarketStack.from_config()


class TestSearchStockNews:
    def test_returns_news_on_success(self, stack):
        fake_jsonp = json.dumps({
            "result": {
                "cmsArticleWebOld": [
                    {
                        "title": "贵州茅台业绩超预期",
                        "content": "茅台2024年净利润同比增长15%...",
                        "date": "2024-03-15 10:30:00",
                        "mediaName": "东方财富",
                        "url": "https://example.com/news/1",
                    },
                    {
                        "title": "白酒板块集体走强",
                        "content": "白酒板块今日领涨...",
                        "date": "2024-03-15 09:45:00",
                        "mediaName": "新浪财经",
                        "url": "https://example.com/news/2",
                    },
                ]
            }
        })
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = fake_jsonp

        with patch("requests.get", return_value=mock_resp) as get:
            result = json.loads(tool_search_stock_news(stack, symbol="600519", limit=5))

        request = json.loads(get.call_args.kwargs["params"]["param"])
        assert request["param"]["cmsArticleWebOld"]["sort"] == "time"
        assert result["symbol"] == "600519"
        assert result["count"] == 2
        assert result["news"][0]["title"] == "贵州茅台业绩超预期"
        assert result["news"][0]["source"] == "东方财富"
        assert "url" in result["news"][0]

    def test_returns_empty_on_no_data(self, stack):
        fake_jsonp = json.dumps({"result": {"cmsArticleWebOld": []}})
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = fake_jsonp

        with patch("requests.get", return_value=mock_resp):
            result = json.loads(tool_search_stock_news(stack, symbol="000001", limit=3))

        assert result["count"] == 0
        assert result["news"] == []

    @pytest.mark.parametrize("body", [{}, {"result": {"cmsArticleWebOld": {}}},
                                      {"result": {"cmsArticleWebOld": [None]}},
                                      {"code": 1, "result": {"cmsArticleWebOld": []}}])
    def test_invalid_provider_payload_is_not_a_successful_empty_search(self, stack, body):
        response = MagicMock(text=json.dumps(body))
        with patch("requests.get", return_value=response):
            result = json.loads(tool_search_stock_news(stack, symbol="000001"))

        assert result == {"symbol": "000001", "news": [], "error": "新闻来源返回格式不完整"}

    def test_batch_preserves_each_symbol_time_and_fetch_state_through_publication(self, stack, monkeypatch):
        from trade_compass_agent.runtime.report_contract import EvidenceCatalog, Observation, ReportDocument, validate_document
        from trade_compass_agent.runtime.report_quality import assess_data_quality

        items = [{"title": "来源中的新闻标题", "date": "2026-12-04 07:51:00",
                  "mediaName": "供应商刊载媒体", "url": "https://example.com/a"}]

        def get(_url, *, params, **_kwargs):
            symbol = json.loads(params["param"])["keyword"]
            if symbol == "001280":
                raise TimeoutError("timed out")
            rows = items if symbol == "600519" else []
            return MagicMock(text=json.dumps({"result": {"cmsArticleWebOld": {"list": rows}}}))

        monkeypatch.setattr("trade_compass_agent.runtime.tools.search.rate_limit_domain", lambda _url: None)
        with patch("requests.get", side_effect=get):
            raw = tool_batch_search_news(stack, symbols="600519,000001,001280")

        result = json.loads(raw)
        assert result["count"] == 2
        assert result["results"] == {"600519": [{"title": "来源中的新闻标题", "date": "2026-12-04 07:51:00",
            "published_at": "2026-12-04 07:51:00", "source": "供应商刊载媒体", "url": "https://example.com/a"}],
            "000001": []}
        assert result["errors"] == {"001280": "Timeout"}
        warnings = assess_data_quality([("batch_search_news", raw)]).warnings
        assert set(warnings) == {"批量个股新闻（000001）返回 0 条", "批量个股新闻（001280）暂不可用"}
        evidence = EvidenceCatalog.build([("batch_search_news", raw)], run_scope="batch-news")
        headline, = (fact for fact in evidence.facts.values() if fact.metric == "title")
        assert (headline.entity, headline.observed_at, headline.pointer) == (
            "600519", "2026-12-03T23:51:00+00:00", "/results/600519/0/title")
        document = ReportDocument(schema_version=1, items=[
            Observation(id="headline", type="fact", section="overview", ref=headline.id),
        ])
        findings, rendered, _ = validate_document(document, evidence)
        assert not findings
        assert "2026-12-04 07:51:00" in rendered["headline"]
        assert "供应商刊载媒体" in rendered["headline"]
        assert "https://example.com/a" in rendered["headline"]

    def test_batch_search_news_bounds_each_request(self, stack):
        with patch(
            "trade_compass_agent.runtime.tools.batch.run_with_timeout",
            side_effect=TimeoutError("news request timed out"),
        ) as timeout_guard:
            result = json.loads(
                tool_batch_search_news(stack, symbols="600519,000001", limit_per_symbol=2)
            )

        assert result["count"] == 0
        assert set(result["errors"]) == {"600519", "000001"}
        assert timeout_guard.call_count == 2

    def test_returns_error_on_timeout(self, stack):
        with patch("requests.get", side_effect=TimeoutError("timed out")):
            result = json.loads(tool_search_stock_news(stack, symbol="600519"))

        assert "error" in result
        assert result["news"] == []


class TestSearchAnnouncements:
    def test_returns_announcements(self, stack):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "data": {
                "list": [
                    {"title": "关于回购股份的公告", "notice_date": "2024-03-10 08:00:00"},
                ]
            }
        }

        with patch("requests.get", return_value=mock_resp):
            result = json.loads(tool_search_announcements(stack, symbol="600519", limit=5))

        assert result["count"] == 1
        assert result["announcements"][0]["title"] == "关于回购股份的公告"

    def test_returns_empty_on_api_error(self, stack):
        with patch("requests.get", side_effect=Exception("API error")):
            result = json.loads(tool_search_announcements(stack, symbol="600519", limit=5))

        assert result["announcements"] == []
        assert "error" in result


class TestWebSearch:
    def test_uses_ddg_without_api_key(self):
        import sys

        mock_module = MagicMock()
        mock_ddgs_instance = MagicMock()
        mock_ddgs_instance.__enter__ = MagicMock(return_value=mock_ddgs_instance)
        mock_ddgs_instance.__exit__ = MagicMock(return_value=False)
        mock_ddgs_instance.text.return_value = [
            {"title": "A股分析", "href": "https://example.com", "body": "市场近期表现..."},
        ]
        mock_module.DDGS.return_value = mock_ddgs_instance
        sys.modules["ddgs"] = mock_module
        engines = MagicMock()
        engines.ENGINES = {"text": {"brave": object}}
        sys.modules["ddgs.engines"] = engines

        try:
            with patch.dict("os.environ", {"TAVILY_API_KEY": "", "WEB_SEARCH_PROVIDER": "auto"}, clear=False):
                result = json.loads(tool_web_search(query="A股市场趋势", limit=3))
        finally:
            del sys.modules["ddgs"]
            del sys.modules["ddgs.engines"]

        assert result["provider"] == "brave"
        assert result["count"] == 1
        assert result["results"][0]["title"] == "A股分析"

    def test_uses_tavily_with_api_key_without_optional_sdk(self):
        response = MagicMock()
        response.json.return_value = {
            "answer": "A股市场近期震荡上行",
            "results": [
                {
                    "title": "A股市场分析", "url": "https://example.com/analysis",
                    "content": "近期市场表现良好...", "published_date": "2026-09-11",
                },
            ],
        }
        with (
            patch.dict("sys.modules", {"tavily": None, "ddgs": None}),
            patch.dict("os.environ", {"TAVILY_API_KEY": "test-key", "WEB_SEARCH_PROVIDER": "tavily"}, clear=False),
            patch("requests.post", return_value=response) as post,
        ):
            result = json.loads(tool_web_search(query="A股趋势", limit=3))

        assert result["provider"] == "tavily"
        assert result["query"] == "A股趋势"
        assert result["answer"] == "A股市场近期震荡上行"
        assert result["count"] == 1
        assert result["results"][0]["published_date"] == "2026-09-11"
        assert post.call_args.args == ("https://api.tavily.com/search",)
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer test-key"
        assert post.call_args.kwargs["timeout"] == (2, 7)

    @pytest.mark.parametrize("rows", [[], [{"title": "no source link"}]])
    def test_tavily_does_not_report_empty_response_as_success(self, rows):
        response = MagicMock()
        response.json.return_value = {"answer": "unverified answer", "results": rows}
        with (
            patch.dict("os.environ", {"TAVILY_API_KEY": "test-key", "WEB_SEARCH_PROVIDER": "tavily"}),
            patch("requests.post", return_value=response),
        ):
            result = json.loads(tool_web_search(query="test"))
        assert "no usable search results" in result["error"]
        assert result["provider"] == "tavily"
        assert result["results"] == []
        assert "answer" not in result

    @pytest.mark.parametrize("status", [401, 429, 500])
    def test_tavily_http_failure_is_visible_to_agent(self, status):
        import requests

        response = requests.Response()
        response.status_code = status
        response.url = "https://api.tavily.com/search"
        with (
            patch.dict("os.environ", {"TAVILY_API_KEY": "test-key", "WEB_SEARCH_PROVIDER": "tavily"}),
            patch("requests.post", return_value=response),
        ):
            result = json.loads(tool_web_search(query="test"))
        assert str(status) in result["error"]
        assert result["provider"] == "tavily"
        assert result["results"] == []
        assert "test-key" not in json.dumps(result)

    def test_tavily_hung_request_has_total_deadline(self):
        import threading
        import time
        from trade_compass_agent.data.network import run_with_timeout

        release = threading.Event()
        def fetch(*args, **kwargs):
            release.wait(1)

        with (
            patch.dict("os.environ", {"TAVILY_API_KEY": "test-key", "WEB_SEARCH_PROVIDER": "tavily"}),
            patch("requests.post", side_effect=fetch),
            patch(
                "trade_compass_agent.runtime.tools.search.run_with_timeout",
                side_effect=lambda fn, timeout, label: run_with_timeout(fn, 0.02, label),
            ) as guard,
        ):
            start = time.monotonic()
            try:
                result = json.loads(tool_web_search(query="test"))
            finally:
                release.set()
        assert time.monotonic() - start < 0.5
        assert guard.call_args.args[1] == 10
        assert "error" in result


class TestMarketFlash:
    def test_returns_alerts(self):
        items = [
            {"time": "2024-03-15 10:30:00", "content": "白酒板块集体走强"},
            {"time": "2024-03-15 10:25:00", "content": "半导体板块异动"},
        ]
        with patch("trade_compass_agent.runtime.tools.search._fetch_cls_flash", return_value=items):
            result = json.loads(tool_search_market_flash(limit=5))
        assert result["count"] == 2
        assert result["source"] == "cls"
        assert "白酒" in result["alerts"][0]["content"]

    def test_returns_empty_on_error(self):
        with patch("requests.get", side_effect=TimeoutError("timeout")):
            result = json.loads(tool_search_market_flash())
        assert result["alerts"] == []
        assert "error" in result


class TestHotStocks:
    def test_returns_ranking(self):
        fake_rows = [
            {"symbol": "600519", "name": "贵州茅台", "rank": 1, "change_pct": 2.5},
            {"symbol": "300750", "name": "宁德时代", "rank": 2, "change_pct": -1.2},
        ]

        with patch(
            "trade_compass_agent.runtime.tools.search._fetch_hot_stock_rows",
            return_value=(fake_rows, "eastmoney"),
        ):
            result = json.loads(tool_search_hot_stocks(limit=10))

        assert result["count"] == 2
        assert result["stocks"][0]["symbol"] == "600519"
        assert result["stocks"][0]["rank"] == 1

    def test_returns_empty_on_error(self):
        with patch(
            "trade_compass_agent.runtime.tools.search.run_with_timeout",
            side_effect=Exception("network error"),
        ):
            result = json.loads(tool_search_hot_stocks())

        assert result["stocks"] == []

    def test_falls_back_to_sina(self):
        fake_rows = [{"symbol": "002851", "name": "麦格米特", "rank": 1, "change_pct": 10.0}]
        with patch(
            "trade_compass_agent.runtime.tools.search._fetch_em_hot_stock_rows",
            side_effect=Exception("push2 down"),
        ), patch(
            "trade_compass_agent.runtime.tools.search._fetch_sina_hot_stock_rows",
            return_value=fake_rows,
        ):
            result = json.loads(tool_search_hot_stocks(limit=5))

        assert result["count"] == 1
        assert result["source"] == "sina"


class TestLhb:
    def test_returns_entries(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "success": True,
            "result": {
                "data": [
                    {
                        "SECURITY_CODE": "600519",
                        "SECURITY_NAME_ABBR": "贵州茅台",
                        "TRADE_DATE": "2024-03-15",
                        "EXPLANATION": "日涨幅偏离值达7%",
                        "BILLBOARD_NET_AMT": 50000000,
                        "CHANGE_RATE": 7.0,
                    },
                ]
            },
        }

        with patch("requests.get", return_value=mock_resp):
            result = json.loads(tool_search_lhb(limit=5))

        assert result["count"] == 1
        assert result["entries"][0]["symbol"] == "600519"
        assert result["entries"][0]["net_buy"] == 0.5

    def test_filters_by_symbol(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "success": True,
            "result": {
                "data": [
                    {
                        "SECURITY_CODE": "600519",
                        "SECURITY_NAME_ABBR": "贵州茅台",
                        "TRADE_DATE": "2024-03-15",
                        "EXPLANATION": "涨幅偏离",
                        "BILLBOARD_NET_AMT": 5000,
                        "CHANGE_RATE": 3.0,
                    },
                ]
            },
        }

        with patch("requests.get", return_value=mock_resp):
            result = json.loads(tool_search_lhb(symbol="600519", limit=5))

        assert result["count"] == 1
        assert result["entries"][0]["symbol"] == "600519"

    def test_returns_empty_on_timeout(self):
        with patch("requests.get", side_effect=TimeoutError("timeout")):
            result = json.loads(tool_search_lhb())

        assert result["entries"] == []
        assert "error" in result


class TestConceptBoards:
    def test_returns_boards(self):
        fake_rows = [
            {"f14": "人工智能", "f3": 3.5, "f128": "科大讯飞", "f8": 5.2},
            {"f14": "新能源车", "f3": 2.1, "f128": "比亚迪", "f8": 3.8},
        ]

        with patch(
            "trade_compass_agent.runtime.tools.search._fetch_board_rows",
            return_value=(fake_rows, "eastmoney"),
        ):
            result = json.loads(tool_search_concept_boards(limit=10))

        assert result["count"] == 2
        assert result["boards"][0]["name"] == "人工智能"
        assert result["boards"][0]["change_pct"] == 3.5

    def test_returns_empty_on_error(self):
        with patch(
            "trade_compass_agent.runtime.tools.search.run_with_timeout",
            side_effect=Exception("error"),
        ):
            result = json.loads(tool_search_concept_boards())

        assert result["boards"] == []


    def test_falls_back_to_sina(self):
        fake_rows = [
            {"f14": "石墨烯", "f3": 5.3, "f128": "ST南都", "f8": 403.0},
        ]
        with patch(
            "trade_compass_agent.runtime.tools.search._fetch_em_board_rows",
            side_effect=Exception("push2 down"),
        ), patch(
            "trade_compass_agent.runtime.tools.search._fetch_sina_board_rows",
            return_value=fake_rows,
        ):
            result = json.loads(tool_search_concept_boards(limit=5))

        assert result["count"] == 1
        assert result["source"] == "sina"
        assert result["boards"][0]["name"] == "石墨烯"


class TestXueqiuHot:
    def test_returns_stocks(self):
        fake_sina = [
            {"symbol": "sh600519", "name": "贵州茅台", "netamount": "5000000000", "changeratio": "0.025"},
            {"symbol": "sz300750", "name": "宁德时代", "netamount": "3000000000", "changeratio": "-0.012"},
        ]

        with patch("requests.get") as mock_get:
            mock_resp = mock_get.return_value
            mock_resp.raise_for_status = lambda: None
            mock_resp.json.return_value = fake_sina
            result = json.loads(tool_search_xueqiu_hot(limit=10))

        assert result["count"] == 2
        assert result["stocks"][0]["name"] == "贵州茅台"
        assert result["stocks"][0]["symbol"] == "600519"
        assert result["source"] == "sina_moneyflow"

    def test_returns_empty_on_error(self):
        with patch("requests.get", side_effect=Exception("timeout")):
            result = json.loads(tool_search_xueqiu_hot())

        assert result["stocks"] == []


class TestMarketActivity:
    def test_returns_activities(self):
        import pandas as pd

        fake_df = pd.DataFrame([
            {"代码": "600519", "名称": "贵州茅台", "时间": "10:15:00"},
            {"代码": "300750", "名称": "宁德时代", "时间": "10:20:00"},
        ])

        with patch("trade_compass_agent.runtime.tools.search.run_with_timeout", return_value=fake_df):
            result = json.loads(tool_search_market_activity(limit=10))

        assert result["count"] > 0
        assert result["activities"][0]["symbol"] == "600519"
        assert result["activities"][0]["event_type"] == "火箭发射"

    def test_returns_empty_on_error(self):
        with patch(
            "trade_compass_agent.runtime.tools.search.run_with_timeout",
            side_effect=Exception("fail"),
        ):
            result = json.loads(tool_search_market_activity())

        assert result["activities"] == []
        assert result["count"] == 0


class TestIndustryBoards:
    def test_returns_boards(self):
        fake_rows = [
            {"f14": "白酒", "f3": 4.2, "f128": "贵州茅台", "f8": 2.5, "f104": 8, "f105": 1},
            {"f14": "半导体", "f3": -1.3, "f128": "中芯国际", "f8": 3.1, "f104": 3, "f105": 15},
        ]

        with patch(
            "trade_compass_agent.runtime.tools.search._fetch_board_rows",
            return_value=(fake_rows, "eastmoney"),
        ):
            result = json.loads(tool_search_industry_boards(limit=10))

        assert result["count"] == 2
        assert result["boards"][0]["name"] == "白酒"
        assert result["boards"][0]["up_count"] == 8

    def test_returns_empty_on_error(self):
        with patch(
            "trade_compass_agent.runtime.tools.search.run_with_timeout",
            side_effect=Exception("error"),
        ):
            result = json.loads(tool_search_industry_boards())

        assert result["boards"] == []


def analyst_response(*rows):
    reply = MagicMock()
    reply.__enter__.return_value = reply
    reply.status_code = 200
    items = [dict({"stockCode": "600519", "market": "SHANGHAI"}, **row) for row in rows]
    body = dict(data=items, hits=len(items), size=len(items), pageNo=1, TotalPage=int(bool(items)))
    reply.iter_content.return_value = [json.dumps(body).encode()]
    reply.json.return_value = body
    return reply


class TestResearchReports:
    def test_returns_reports(self):
        mock_resp = analyst_response(dict(title="茅台2024年报点评：业绩稳健增长", orgSName="中信证券",
                                           researcher="张三", publishDate="2024-03-18", emRatingName="买入"))

        with patch("requests.get", return_value=mock_resp):
            result = json.loads(tool_search_research_reports(symbol="600519", limit=5))

        assert result["symbol"] == "600519"
        assert result["count"] == 1
        assert "茅台" in result["reports"][0]["title"]
        assert result["reports"][0]["org"] == "中信证券"

    def test_returns_empty_on_error(self):
        with patch("requests.get", side_effect=TimeoutError("timeout")):
            result = json.loads(tool_search_research_reports(symbol="600519"))

        assert result["reports"] == []


class TestInstituteRecommend:
    def test_returns_recommendations(self):
        mock_resp = analyst_response(
            dict(orgSName="中信证券", emRatingName="买入", predictThisYearEps="74.1", publishDate="2024-03-15",
                 indvAimPriceT="2100.00", indvAimPriceL=2100, title="茅台点评"),
            dict(orgSName="国泰君安", emRatingName="增持", predictThisYearEps="73.5", publishDate="2024-03-10",
                 title="茅台调研"),
        )

        with patch("requests.get", return_value=mock_resp):
            result = json.loads(tool_search_institute_recommend(symbol="600519", limit=5))

        assert result["symbol"] == "600519"
        assert result["count"] == 2
        assert result["recommendations"][0]["org"] == "中信证券"
        assert result["recommendations"][0]["rating"] == "买入"
        assert [item["target_price"] for item in result["recommendations"]] == ["2100.00", ""]

    @pytest.mark.parametrize("upper,lower", [
        ("86", "76"), (None, "23"), (0, 0), (True, True), ("-1", "-1"), ("NaN", "NaN"), ("inf", "inf"),
    ])
    def test_uncertain_target_is_not_a_point_quote_or_eps(self, upper, lower):
        reply = analyst_response(dict(indvAimPriceT=upper, indvAimPriceL=lower, predictThisYearEps="1.23"))
        with patch("requests.get", return_value=reply) as get:
            output = json.loads(tool_search_institute_recommend(symbol="600519.SH"))
        assert output["recommendations"][0]["target_price"] == ""
        assert get.call_args.kwargs["params"]["code"] == "600519"

    @pytest.mark.parametrize("call,key", [
        (tool_search_institute_recommend, "recommendations"), (tool_search_research_reports, "reports"),
    ])
    @pytest.mark.parametrize("change", [dict(market="SHENZHEN"), dict(stockCode="600520"), dict(stockCode=None)])
    def test_mismatched_issuer_is_not_a_rating_or_an_empty_result(self, call, key, change):
        with patch("requests.get", return_value=analyst_response({}, change)):
            output = json.loads(call(symbol="sh600519"))
        assert output[key] == [] and output["error"]
        with patch("requests.get", return_value=analyst_response()):
            output = json.loads(call(symbol="sh600519"))
        assert output == {"symbol": "sh600519", "count": 0, key: []}

    def test_returns_empty_on_error(self):
        with patch("requests.get", side_effect=Exception("no data")):
            result = json.loads(tool_search_institute_recommend(symbol="000001"))

        assert result["recommendations"] == []


class TestSearchX:
    def test_returns_error_without_api_key(self):
        with patch.dict("os.environ", {"XAI_API_KEY": ""}, clear=False):
            result = json.loads(tool_search_x(query="NVDA earnings"))

        assert "error" in result
        assert "XAI_API_KEY" in result["error"]

    def test_returns_results_with_api_key(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "NVDA reported strong Q1 earnings...",
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "title": "@Serenity on NVDA",
                                    "url": "https://x.com/Serenity/status/123",
                                },
                            ],
                        }
                    ],
                }
            ]
        }

        with patch.dict("os.environ", {"XAI_API_KEY": "xai-test-key"}, clear=False):
            with patch("httpx.Client") as mock_client_cls:
                mock_client = MagicMock()
                mock_client.__enter__ = MagicMock(return_value=mock_client)
                mock_client.__exit__ = MagicMock(return_value=False)
                mock_client.post.return_value = mock_response
                mock_client_cls.return_value = mock_client

                result = json.loads(tool_search_x(
                    query="NVDA earnings",
                    handles=["Serenity"],
                    days_back=3,
                ))

        assert result["provider"] == "xai_x_search"
        assert "NVDA" in result["answer"]
        assert result["citations"][0]["title"] == "@Serenity on NVDA"
        assert result["handles_filter"] == ["Serenity"]

    def test_handles_api_error(self):
        with patch.dict("os.environ", {"XAI_API_KEY": "xai-key"}, clear=False):
            with patch("httpx.Client") as mock_client_cls:
                mock_client = MagicMock()
                mock_client.__enter__ = MagicMock(return_value=mock_client)
                mock_client.__exit__ = MagicMock(return_value=False)
                mock_client.post.side_effect = Exception("connection refused")
                mock_client_cls.return_value = mock_client

                result = json.loads(tool_search_x(query="test"))

        assert "error" in result
        assert "xAI" in result["error"]
