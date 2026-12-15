import pytest

from optogram.intelligence import ranking
from optogram.paths import Paths
from optogram.service import OptogramService


def test_mmr_remembers_similarity_to_earlier_selections():
    # Identical scores: retain input order on ties, but keep the duplicate of the
    # first title behind novel titles even after choosing the second title.
    items = [(dict(title=title, author=str(i)), {"score": 1.0})
             for i, title in enumerate(["sparse retrieval", "sparse retrieval", "audio", "image"])]
    picks = ranking.select_mmr(items, limit=4)
    assert [item["author"] for item, _ in picks] == ["0", "2", "3", "1"]


def candidate(
    bvid,
    title,
    author="UP",
    duration=900,
    play=1000,
    comments=10,
    favorites=20,
    description="全流程 教程",
    typename="计算机技术",
):
    return {
        "bvid": bvid,
        "aid": 42,
        "title": title,
        "author": author,
        "author_mid": author,
        "typename": typename,
        "duration_seconds": duration,
        "play_count": play,
        "comment_count": comments,
        "favorites_count": favorites,
        "published_at": 1,
        "description": description,
        "tags": "AI",
        "url": f"https://www.bilibili.com/video/{bvid}",
    }


class SearchClient:
    async def search_videos(self, query, session_id, page=1, limit=20, order=None):
        if query == "bad":
            raise RuntimeError("blocked")
        return [
            candidate("BV1111111111", "AI workflow full tutorial", "A", 1500, 50000, 50, 4000),
            candidate("BV2222222222", "AI workflow short review", "B", 200, 1000, 2, 20),
            candidate("BV3333333333", "AI workflow long discussion", "C", 900, 3000, 30, 150),
            candidate("BV4444444444", "AI workflow duplicate author 1", "A", 800, 200, 1, 10),
            candidate("BV5555555555", "AI workflow duplicate author 2", "A", 800, 100, 1, 5),
            candidate("BV6666666666", "AI workflow duplicate author 3", "A", 800, 100, 1, 5),
        ]

    async def resolve_bvid(self, source):
        return source

    async def metadata(self, bvid, page, allow_credential, session_id):
        return {
            "id": f"{bvid}_p1",
            "bvid": bvid,
            "aid": 42,
            "cid": 43,
            "page": 1,
            "page_count": 3,
            "pages_summary": [
                {"page": 1, "title": "课程介绍", "duration": 180},
                {"page": 2, "title": "工作流配置与实战", "duration": 900},
                {"page": 3, "title": "总结", "duration": 120},
            ],
            "title": "Test",
            "part_title": "课程介绍",
            "description": "官方仓库 https://github.com/example/repo",
            "duration": 900,
            "owner": "UP",
            "owner_mid": 7,
            "copyright": "original",
            "stat": {"view": 50000, "like": 3000, "coin": 1500, "favorite": 4000, "reply": 50, "share": 100},
            "url": f"https://www.bilibili.com/video/{bvid}?p=1",
            "metadata_credential_used": False,
        }

    async def transcript(self, video, allow_credential, session_id):
        return {
            "status": "no_public_subtitle",
            "segments": [],
            "credential_used": False,
            "credential_may_help": True,
        }

    async def comments(self, video, session_id):
        return {
            "status": "available",
            "comments": [
                {
                    "id": "1",
                    "parent_id": None,
                    "like_count": 320,
                    "is_pinned": False,
                    "is_up": False,
                    "created_at": 1,
                    "text": "课代表省流：03:10 开始实操配置，08:45 是核心避坑点",
                    "reply_count": 5,
                },
                {
                    "id": "2",
                    "parent_id": None,
                    "like_count": 600,
                    "is_pinned": False,
                    "is_up": False,
                    "created_at": 1,
                    "text": "AI证明，AI解读，AI做视频，AI配音，碳基生物只会眩晕瘫坐了",
                    "reply_count": 10,
                },
            ],
            "message": "",
        }


@pytest.mark.asyncio
async def test_search_returns_ranked_candidates_depth_hints_and_partial_failures(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service, "_client", lambda session_id: SearchClient())
    result = await service.search(
        "AI workflow",
        related_queries=["bad"],
        session_id="session",
        goal="教程 工作流 实战",
        limit=4,
        probe=1,
    )
    assert result["status"] == "partial"
    assert result["errors"][0]["query"] == "bad"
    assert result["result_count"] == 4
    assert "depth_cost_guide" not in result
    assert "warnings" not in result
    assert "next_step" not in result
    assert "token_usage" not in result
    assert result["evidence_tokens_est"] > 0
    top = result["results"][0]
    assert top["recommended_depth"] == "transcript"
    assert top["source_tier"] == "primary"
    assert "https://github.com/example/repo" in top["extracted_links"]
    assert "description" not in top  # probed items omit description in concise mode
    assert "url" not in top
    assert "ranking" not in top
    assert top["probe"]["status"] == "ok"
    assert top["probe"]["copyright"] == "original"
    assert top["probe"]["coin_rate"] == 0.03
    assert top["probe"]["suggested_page"]["page"] == 2
    assert any("课代表省流" in clue["text"] for clue in top["probe"]["top_comment_clues"])
    # Playful AI joke comment must not trigger false-positive low_density_risk
    assert "low_density_risk" not in top.get("signals", [])
    authors = [item["author"] for item in result["results"]]
    assert authors.count("A") <= 2

    # detail=True restores full diagnostic fields
    detailed = await service.search(
        "AI workflow",
        related_queries=["bad"],
        session_id="session",
        goal="教程 工作流 实战",
        limit=4,
        probe=1,
        detail=True,
    )
    assert detailed["depth_cost_guide"]
    assert detailed["token_usage"]["engine_model"]["status"] == "not_called"
    assert detailed["results"][0]["ranking"]["score"] > 0
    assert detailed["results"][0]["url"].startswith("https://")


@pytest.mark.asyncio
async def test_howto_search_demotes_off_topic_high_play_repost(tmp_path, monkeypatch):
    class TutorialClient(SearchClient):
        async def search_videos(self, query, session_id, page=1, limit=20, order=None):
            return [
                candidate(
                    "BV1BVEs6LENZ",
                    "【2026最新Codex】Codex保姆级完整教程-Codex新手保姆级教程-最强AI助手！",
                    author="搬运号",
                    duration=5676,
                    play=3686573,
                    comments=29162,
                    favorites=137205,
                    description="Codex APP 比起 Claude Code 额度更高，功能更全",
                ),
                candidate(
                    "BV14rzQB9EJj",
                    "Claude Code 从 0 到 1 全攻略：MCP / SubAgent / Agent Skill / Hook",
                    author="马克的技术工作坊",
                    duration=2685,
                    play=1349258,
                    comments=2534,
                    favorites=111130,
                    description="时间戳：01:09 安装 01:43 登录 06:00 实战",
                ),
                candidate(
                    "BV1TTR8BaEnL",
                    "Claude Code 零基础终极教程：安装、换模型、插件、Hooks、Skills",
                    author="木子不写代码",
                    duration=3180,
                    play=217731,
                    comments=796,
                    favorites=22166,
                    description="最完整的 Claude Code 零基础系统教程",
                ),
            ]

    service = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service, "_client", lambda session_id: TutorialClient())
    result = await service.search(
        "Claude Code 教程",
        session_id="session",
        goal="Claude Code 实操教程与工作流",
        limit=5,
        probe=0,
    )
    bvids = [item["bvid"] for item in result["results"]]
    assert bvids.index("BV14rzQB9EJj") < bvids.index("BV1BVEs6LENZ")
    assert bvids.index("BV1TTR8BaEnL") < bvids.index("BV1BVEs6LENZ")
    by_bvid = {item["bvid"]: item for item in result["results"]}
    assert "has_chapters" in by_bvid["BV14rzQB9EJj"]["signals"]
    assert "clickbait" in by_bvid["BV1BVEs6LENZ"]["signals"]


@pytest.mark.asyncio
async def test_fact_check_ranking_separates_primary_analysis_slop_and_short_creative(
    tmp_path, monkeypatch
):
    class FactCheckClient(SearchClient):
        async def search_videos(self, query, session_id, page=1, limit=20, order=None):
            return [
                candidate(
                    "BV15aytzcENP",
                    "Claude 证明了黎曼猜想？11分钟讲清它到底证明了什么、还差哪几步",
                    author="频谱之外",
                    duration=701,
                    play=1460709,
                    comments=9508,
                    favorites=14729,
                    description="2026 年 11 月 20 日，数学家阿尔波格与 Claude 公开了一份 Lean 证明。",
                    typename="科学科普",
                ),
                candidate(
                    "BV1zXyvzfE1f",
                    "真的大结局了！Lean社区正式确认：黎曼猜想证明通过验证",
                    author="钰子一",
                    duration=320,
                    play=1091278,
                    comments=8248,
                    favorites=3767,
                    description="参考资料：https://leanprover-community.github.io/blog/posts/riemann-hypothesis/ https://alpo.ge/remark.pdf",
                    typename="科学科普",
                ),
                candidate(
                    "BV1gRySzRE6u",
                    "黎曼猜想证明反转？学者Nielsen发论文质疑「黎曼猜想证明无效」？陶哲轩和罗博深等人类数学家集体陷入焦虑！",
                    author="达芬奇矩阵",
                    duration=1453,
                    play=444615,
                    comments=2083,
                    favorites=2413,
                    description="随即有反驳论文爆出代码存在大量返回真的函数。",
                    typename="科学科普",
                ),
                candidate(
                    "BV1A1yxzCE15",
                    "最后一颗明珠 Claude × 黎曼猜想",
                    author="凛雪_Yuki",
                    duration=81,
                    play=627484,
                    comments=7606,
                    favorites=17331,
                    description="等数学家们解读完Claude大人的神谕后再做个重置版",
                    typename="动画",
                ),
                candidate(
                    "BV15eyazLEmH",
                    "数学界的黑色星期五，黎曼猜想被证明了，Lean 凭什么算数？",
                    author="分形香蕉",
                    duration=529,
                    play=479826,
                    comments=3394,
                    favorites=4841,
                    description="他没有发论文，只放出了一千七百万行 Lean 代码。",
                    typename="科学科普",
                ),
                candidate(
                    "BV1TkytzWE3Z",
                    "卧槽？167年的黎曼猜想被我证了？？我本人都是刷到才知道",
                    author="Claude大小姐的日记本",
                    duration=228,
                    play=240157,
                    comments=5102,
                    favorites=2596,
                    description="11 月 20 日，Anthropic 数学家宣布形式化证明。",
                    typename="科学科普",
                ),
            ]

    service = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service, "_client", lambda session_id: FactCheckClient())
    result = await service.search(
        "黎曼猜想 Claude 解决",
        session_id="session",
        goal="事实核查，优先一手资料和严谨解析",
        limit=6,
        probe=0,
    )
    by_bvid = {item["bvid"]: item for item in result["results"]}
    bvids = [item["bvid"] for item in result["results"]]

    # Primary links detected and triaged cheaply
    assert by_bvid["BV1zXyvzfE1f"]["source_tier"] == "primary"
    assert by_bvid["BV1zXyvzfE1f"]["recommended_depth"] == "metadata"
    # High-quality AI-assisted explainers are NOT misflagged as low_density_risk
    assert "low_density_risk" not in by_bvid["BV15aytzcENP"].get("signals", [])
    assert "low_density_risk" not in by_bvid["BV15eyazLEmH"].get("signals", [])
    # Standard AI slop and joke AI account are flagged and demoted
    assert "low_density_risk" in by_bvid["BV1gRySzRE6u"].get("signals", [])
    assert by_bvid["BV1gRySzRE6u"]["recommended_depth"] == "comments"
    assert "low_density_risk" in by_bvid["BV1TkytzWE3Z"].get("signals", [])
    # High-quality explainers outrank slop, joke account, and short creative fan-art
    assert bvids.index("BV15aytzcENP") < bvids.index("BV1gRySzRE6u")
    assert bvids.index("BV15eyazLEmH") < bvids.index("BV1A1yxzCE15")
    assert bvids.index("BV15eyazLEmH") < bvids.index("BV1TkytzWE3Z")


@pytest.mark.asyncio
async def test_multi_term_chinese_query_penalizes_partial_topic_drift(tmp_path, monkeypatch):
    class DriftClient(SearchClient):
        async def search_videos(self, query, session_id, page=1, limit=20, order=None):
            return [
                candidate(
                    "BV1111111111",
                    "6GB显存也能玩！本地部署开源3D生成器",
                    author="A",
                    duration=900,
                    play=500000,
                    comments=500,
                    favorites=40000,
                    description="本地部署 3D 模型",
                ),
                candidate(
                    "BV2222222222",
                    "本地部署大模型显卡推荐与显存对比实测",
                    author="B",
                    duration=900,
                    play=80000,
                    comments=300,
                    favorites=4000,
                    description="消费级显卡跑本地大模型对比评测",
                ),
            ]

    service = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service, "_client", lambda session_id: DriftClient())
    result = await service.search(
        "本地部署 大模型 显卡 对比 推荐",
        session_id="session",
        goal="对比评测本地跑大模型的显卡性价比",
        limit=4,
        probe=0,
    )
    assert result["results"][0]["bvid"] == "BV2222222222"


def test_pool_stats_and_lexicographic_comment_clues():
    from optogram.intelligence.ranking import extract_comment_clues, pool_stats

    pool = [
        {"_rrf": 0.02, "play_count": 10000, "favorites_count": 200},
        {"_rrf": 0.05, "play_count": 100000, "favorites_count": 6000},
        {"_rrf": 0.03, "play_count": 50000, "favorites_count": 2000},
    ]
    max_rrf, prior_save, max_lp = pool_stats(pool)
    assert max_rrf == 0.05
    assert abs(prior_save - 0.04) < 1e-6  # median of {0.02, 0.04, 0.06}
    assert max_lp > 11.0

    clues = extract_comment_clues(
        [
            {"is_pinned": False, "like_count": 500, "text": "哈哈哈哈太强了"},
            {"is_pinned": False, "like_count": 12, "text": "课代表总结：01:20 讲核心架构"},
            {"is_pinned": True, "like_count": 5, "text": "官方仓库 https://github.com/example/repo"},
        ],
        max_clues=2,
    )
    assert clues["primary_from_comments"] is True
    assert len(clues["clues"]) == 2
    assert clues["clues"][0]["is_pinned"] is True
    assert "课代表" in clues["clues"][1]["text"]


def test_bilingual_ranking_lexicons_and_word_boundaries():
    from optogram.intelligence.ranking import (
        detect_clickbait,
        extract_comment_clues,
        infer_intent,
    )

    assert infer_intent("Docker Compose step by step tutorial", "setup guide") == "howto"
    assert infer_intent("LK-99 room temperature superconductor debunk", "fact check") == "fact_check"
    assert infer_intent("RTX 5090 vs 4090 benchmark review", "worth it") == "review"
    # Word-boundary guard: 'vs' must not match 'devs' or 'csv'
    assert infer_intent("CSV parser internals", "how devs parse CSV") == "learn"
    assert detect_clickbait("You Won't Believe This Insane AI Trick") is True
    assert detect_clickbait("SQLite WAL B-Tree Internals Explained") is False

    en_clues = extract_comment_clues(
        [
            {"is_pinned": False, "like_count": 30, "text": "TL;DR: skip to 04:20 for the benchmark"},
            {"is_pinned": False, "like_count": 25, "text": "Total clickbait and AI slop"},
        ],
        max_clues=2,
    )
    assert en_clues["comment_slop_flag"] is True
    assert len(en_clues["clues"]) == 2

    from optogram.intelligence.ranking import extract_links

    for url in (
        "https://arxiv.org/abs/2501.00001",
        "https://huggingface.co/BAAI/bge-small-en-v1.5",
        "https://openreview.net/forum?id=abc",
        "https://github.com/org/repo",
    ):
        links, tier = extract_links(f"ref: {url}")
        assert links == [url] and tier == "primary"
    # Subdomain boundary check: lookalike domain must not match 'github.com'
    _, fake_tier = extract_links("https://notgithub.com/post")
    assert fake_tier == "secondary"



