import html
import json
import logging
import os
import re
import shutil
import datetime
import time
import asyncio
import sys

# Load .env file
from dotenv import load_dotenv
load_dotenv()

import aiohttp
import requests
from pydantic import BaseModel, Field, HttpUrl, ValidationError
from tqdm import tqdm

from src.scoring import score_story, qualifies_for_deep_analysis

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

PLACEHOLDER_PATTERN = re.compile(r"待補充|TBD|TODO|placeholder", re.IGNORECASE)

MIN_CATEGORIES_PER_RUN = 5


class StoryDigest(BaseModel):
    fact_summary: str = Field(min_length=20, max_length=400)
    judgment: str = Field(min_length=20, max_length=600)
    used_source_urls: list[HttpUrl] = Field(min_length=1, max_length=3)


class StoryRecord(BaseModel):
    title: str
    url: str | None = None
    confidence: int | None = None
    heat: int | None = None
    fact_summary: str = ""
    judgment: str = ""
    used_source_urls: list[str] = Field(default_factory=list)
    body_md: str = ""


class WatchlistItemRecord(BaseModel):
    title: str
    url: str
    tier: int
    seen_count: int


class CategoryArchive(BaseModel):
    category: str
    timestamp: str
    stories: list[StoryRecord] = Field(default_factory=list)
    watchlist: list[WatchlistItemRecord] = Field(default_factory=list)
    no_signal: bool = False


def parse_digest(raw_text: str, allowed_urls: set[str]):
    """Parse and validate a Qwen JSON response into a StoryDigest.

    Returns (StoryDigest, None) on success, or (None, reason) on failure.
    """
    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError) as e:
        return None, f"invalid JSON: {e}"

    try:
        digest = StoryDigest(**data)
    except ValidationError as e:
        return None, f"schema validation failed: {e}"

    if PLACEHOLDER_PATTERN.search(digest.fact_summary) or PLACEHOLDER_PATTERN.search(digest.judgment):
        return None, "placeholder text detected"

    used = {str(u) for u in digest.used_source_urls}
    if not used.issubset(allowed_urls):
        return None, f"used_source_urls not subset of input URLs: {used - allowed_urls}"

    return digest, None


QWEN_BASE_URL = os.environ.get("QWEN_BASE_URL", "http://firstsun-nas:14000/v1")
QWEN_API_KEY = os.environ.get("QWEN_API_KEY")
QWEN_MODEL = os.environ.get("QWEN_MODEL", "delta/qwen3.5-112B")
QWEN_TIMEOUT = int(os.environ.get("QWEN_TIMEOUT", "90"))
QWEN_MAX_RETRIES = int(os.environ.get("QWEN_MAX_RETRIES", "3"))
QWEN_RETRY_BACKOFF = float(os.environ.get("QWEN_RETRY_BACKOFF", "2"))
QWEN_RETRY_MAX_BACKOFF = float(os.environ.get("QWEN_RETRY_MAX_BACKOFF", "10"))
QWEN_RATE_LIMIT_MAX_RETRIES = int(os.environ.get("QWEN_RATE_LIMIT_MAX_RETRIES", "2"))
QWEN_AUTH_FAIL_THRESHOLD = int(os.environ.get("QWEN_AUTH_FAIL_THRESHOLD", "2"))
QWEN_RATE_LIMIT_FAIL_THRESHOLD = int(os.environ.get("QWEN_RATE_LIMIT_FAIL_THRESHOLD", "5"))
QWEN_MAX_PARALLEL = int(os.environ.get("QWEN_MAX_PARALLEL", "3"))

FATAL_AUTH_STATUS_CODES = frozenset({401, 403})
RATE_LIMIT_STATUS_CODE = 429


class QwenFatalError(RuntimeError):
    """Unrecoverable Qwen API error that must fail-fast the summarization run."""


class QwenAuthError(QwenFatalError):
    """Raised when Qwen API repeatedly returns 401/403 authentication errors."""


class QwenRateLimitError(QwenFatalError):
    """Raised when Qwen API repeatedly exhausts retries on HTTP 429."""


class QwenCircuitBreaker:
    """Tracks consecutive fatal Qwen API errors across stories and categories.

    Trips immediately once consecutive auth errors (401/403) or consecutive
    rate-limit exhaustions (429) reach their configured thresholds. Any
    successful response resets the consecutive counters.
    """

    def __init__(
        self,
        auth_fail_threshold: int | None = None,
        rate_limit_fail_threshold: int | None = None,
    ):
        self.auth_fail_threshold = max(
            1, QWEN_AUTH_FAIL_THRESHOLD if auth_fail_threshold is None else auth_fail_threshold
        )
        self.rate_limit_fail_threshold = max(
            1, QWEN_RATE_LIMIT_FAIL_THRESHOLD if rate_limit_fail_threshold is None else rate_limit_fail_threshold
        )
        self.consecutive_auth_failures = 0
        self.consecutive_rate_limit_failures = 0
        self.tripped_error: QwenFatalError | None = None

    @property
    def is_open(self) -> bool:
        return self.tripped_error is not None

    def check(self) -> None:
        if self.tripped_error is not None:
            raise self.tripped_error

    def record_success(self) -> None:
        self.consecutive_auth_failures = 0
        self.consecutive_rate_limit_failures = 0

    def record_auth_failure(self, status_code: int, detail: str = "") -> None:
        self.consecutive_auth_failures += 1
        if self.consecutive_auth_failures >= self.auth_fail_threshold:
            suffix = f" ({detail})" if detail else ""
            err = QwenAuthError(
                f"Qwen API 連續 {self.consecutive_auth_failures} 次回傳認證失敗 HTTP {status_code}{suffix}；"
                "請檢查 QWEN_API_KEY / QWEN_BASE_URL 設定與金鑰有效性。"
            )
            self.tripped_error = err
            raise err

    def record_rate_limit_failure(self, detail: str = "") -> None:
        self.consecutive_rate_limit_failures += 1
        if self.consecutive_rate_limit_failures >= self.rate_limit_fail_threshold:
            suffix = f" ({detail})" if detail else ""
            err = QwenRateLimitError(
                f"Qwen API 連續 {self.consecutive_rate_limit_failures} 篇觸發 HTTP 429 速率／配額限制{suffix}；"
                "請檢查 API 配額與速率上限。"
            )
            self.tripped_error = err
            raise err


def _compute_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Compute a bounded retry delay in seconds, capped by QWEN_RETRY_MAX_BACKOFF."""
    base_delay = QWEN_RETRY_BACKOFF ** attempt
    if retry_after:
        try:
            parsed = float(retry_after.strip())
            if parsed > 0:
                base_delay = max(base_delay, parsed)
        except (ValueError, AttributeError):
            pass
    return min(base_delay, QWEN_RETRY_MAX_BACKOFF)


async def run_qwen_async(session, prompt, story_title, semaphore, breaker=None):
    """Call the local Qwen endpoint asynchronously with progress output."""
    if breaker is not None:
        breaker.check()

    async with semaphore:
        if breaker is not None:
            breaker.check()

        url = QWEN_BASE_URL.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {QWEN_API_KEY}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": QWEN_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "temperature": 0.2,
        }

        last_reason = ""
        rate_limit_retries = 0
        ended_on_rate_limit = False

        for attempt in range(1, QWEN_MAX_RETRIES + 1):
            if breaker is not None:
                breaker.check()

            ended_on_rate_limit = False
            try:
                async with session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=QWEN_TIMEOUT)) as resp:
                    if resp.status in FATAL_AUTH_STATUS_CODES:
                        err_body = " ".join((await resp.text())[:300].split())
                        last_reason = f"HTTP {resp.status}" + (f": {err_body}" if err_body else "")
                        print(f"    ✗ {story_title[:40]}... 認證失敗（不重試）：{last_reason}")
                        sys.stdout.flush()
                        if breaker is not None:
                            breaker.record_auth_failure(resp.status, err_body)
                        return ""

                    if resp.status == RATE_LIMIT_STATUS_CODE:
                        err_body = " ".join((await resp.text())[:300].split())
                        retry_after = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
                        last_reason = "HTTP 429" + (f": {err_body}" if err_body else "")
                        ended_on_rate_limit = True
                        if rate_limit_retries < QWEN_RATE_LIMIT_MAX_RETRIES and attempt < QWEN_MAX_RETRIES:
                            rate_limit_retries += 1
                            delay = _compute_retry_delay(rate_limit_retries, retry_after=retry_after)
                            logging.warning(
                                "Qwen HTTP 429 (%s)，%.1fs 後第 %d/%d 次重試",
                                story_title[:40], delay, rate_limit_retries, QWEN_RATE_LIMIT_MAX_RETRIES,
                            )
                            await asyncio.sleep(delay)
                            continue
                        break

                    if resp.status != 200:
                        last_reason = f"HTTP {resp.status}"
                        if attempt < QWEN_MAX_RETRIES:
                            delay = _compute_retry_delay(attempt)
                            await asyncio.sleep(delay)
                        continue

                    raw = await resp.text()
                    data = json.loads(raw)
                    content = data["choices"][0]["message"]["content"]
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError, KeyError, IndexError) as e:
                last_reason = str(e)[:100]
                if attempt < QWEN_MAX_RETRIES:
                    delay = _compute_retry_delay(attempt)
                    await asyncio.sleep(delay)
                continue

            content = (content or "").strip()
            if not content:
                last_reason = "空回應"
                if attempt < QWEN_MAX_RETRIES:
                    delay = _compute_retry_delay(attempt)
                    await asyncio.sleep(delay)
                continue

            # 清理 AI 加上去的 code block
            if content.startswith("```"):
                content = "\n".join(content.splitlines()[1:-1]) if content.endswith("```") else "\n".join(content.splitlines()[1:])
            if breaker is not None:
                breaker.record_success()
            print(f"    ✓ {story_title[:40]}... 完成")
            sys.stdout.flush()
            return content

        print(f"    ✗ {story_title[:40]}... 失敗：{last_reason}")
        sys.stdout.flush()
        if ended_on_rate_limit and breaker is not None:
            breaker.record_rate_limit_failure(last_reason)
        return ""


def run_qwen(prompt, breaker=None):
    """Call the local Qwen endpoint (OpenAI-compatible) and return raw text.

    Retries up to QWEN_MAX_RETRIES times on transient connection errors,
    non-2xx HTTP, or unparseable/empty responses with bounded exponential backoff.
    Does not retry 401/403 auth errors and caps 429 retries and backoff.
    """
    if breaker is not None:
        breaker.check()

    url = QWEN_BASE_URL.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {QWEN_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": QWEN_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "temperature": 0.2,
    }

    last_reason = ""
    rate_limit_retries = 0
    ended_on_rate_limit = False

    for attempt in range(1, QWEN_MAX_RETRIES + 1):
        if breaker is not None:
            breaker.check()

        ended_on_rate_limit = False
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=QWEN_TIMEOUT)
        except requests.RequestException as e:
            last_reason = f"連線失敗: {e}"
            print(f"❌ Qwen {last_reason} (attempt {attempt}/{QWEN_MAX_RETRIES})")
        else:
            if resp.status_code in FATAL_AUTH_STATUS_CODES:
                err_body = " ".join(resp.text[:300].split())
                last_reason = f"HTTP {resp.status_code}" + (f": {err_body}" if err_body else "")
                print(f"❌ Qwen 認證失敗（不重試）：{last_reason}")
                if breaker is not None:
                    breaker.record_auth_failure(resp.status_code, err_body)
                return ""
            if resp.status_code == RATE_LIMIT_STATUS_CODE:
                err_body = " ".join(resp.text[:300].split())
                retry_after = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
                last_reason = "HTTP 429" + (f": {err_body}" if err_body else "")
                ended_on_rate_limit = True
                print(f"Qwen {last_reason} (attempt {attempt}/{QWEN_MAX_RETRIES})")
                if rate_limit_retries < QWEN_RATE_LIMIT_MAX_RETRIES and attempt < QWEN_MAX_RETRIES:
                    rate_limit_retries += 1
                    delay = _compute_retry_delay(rate_limit_retries, retry_after=retry_after)
                    print(f"⏳ HTTP 429，{delay:.1f}s 後第 {rate_limit_retries}/{QWEN_RATE_LIMIT_MAX_RETRIES} 次重試…")
                    time.sleep(delay)
                    continue
                break
            if resp.status_code != 200:
                last_reason = f"HTTP {resp.status_code}: {resp.text[:500]}"
                print(f"Qwen {last_reason} (attempt {attempt}/{QWEN_MAX_RETRIES})")
            else:
                try:
                    data = resp.json()
                    content = data["choices"][0]["message"]["content"]
                except (ValueError, KeyError, IndexError) as e:
                    last_reason = f"回應解析失敗: {e}"
                    print(f"Qwen {last_reason} (attempt {attempt}/{QWEN_MAX_RETRIES})")
                else:
                    content = (content or "").strip()
                    if not content:
                        last_reason = "空回應"
                        print(f"Qwen {last_reason} (attempt {attempt}/{QWEN_MAX_RETRIES})")
                    else:
                        # 清理 AI 加上去的 code block
                        if content.startswith("```"):
                            content = "\n".join(content.splitlines()[1:-1]) if content.endswith("```") else "\n".join(content.splitlines()[1:])
                        if breaker is not None:
                            breaker.record_success()
                        return content

        if attempt < QWEN_MAX_RETRIES:
            delay = _compute_retry_delay(attempt)
            print(f"⏳ {delay:.1f}s 後重試…")
            time.sleep(delay)

    print(f"❌ Qwen 重試失敗：{last_reason}")
    if ended_on_rate_limit and breaker is not None:
        breaker.record_rate_limit_failure(last_reason)
    return ""


def group_stories(articles):
    """Group a category's articles (already carrying tier/role/sources from fetch.py)
    by fingerprint, so a story hit by multiple feeds in the same run is scored once."""
    grouped = {}
    for art in articles:
        fp = art.get("fingerprint") or art["link"]
        if fp not in grouped:
            grouped[fp] = {
                "title": art["title"],
                "articles": [],
                "sources": art.get("sources") or [{"name": art["source"], "tier": art["tier"], "role": art["role"]}],
                "seen_count": art.get("seen_count", 1),
            }
        grouped[fp]["articles"].append(art)
        # sources/seen_count reflect the latest state seen for this fingerprint in this run
        grouped[fp]["sources"] = art.get("sources") or grouped[fp]["sources"]
        grouped[fp]["seen_count"] = max(grouped[fp]["seen_count"], art.get("seen_count", 1))
    return grouped


def build_prompt_deep(story, allowed_urls):
    content_text = ""
    for art in story["articles"]:
        content_text += f"Source: {art['source']}\nTitle: {art['title']}\nLink: {art['link']}\nContent: {art['content']}\n{'-'*20}\n"

    source_names = ", ".join(sorted({s["name"] for s in story["sources"]}))
    urls_list = "\n".join(f"- {u}" for u in sorted(allowed_urls))

    return f"""你是一位資深的產業分析師。請針對以下同一則新聞的輸入內容，輸出【純 JSON】（不要任何 Markdown 或說明文字），格式如下：

{{"fact_summary": "20-400字的事實摘要，只能陳述輸入內容裡出現的事實", "judgment": "20-600字的產業判斷或影響分析", "used_source_urls": ["至少 1 個、最多 3 個你在 judgment 中引用依據的連結，必須完全取自下方允許的連結清單"]}}

規則：
1. `used_source_urls` 裡的每個網址都必須逐字取自「允許的連結清單」，不可自行編造或修改。
2. `fact_summary`/`judgment` 不可包含「待補充」「TBD」「TODO」「placeholder」等佔位詞。
3. 不要輸出 JSON 以外的任何文字。

累積證據：seen_count={story['seen_count']}，獨立來源={source_names}

允許的連結清單：
{urls_list}

輸入內容：
{content_text}
"""


def render_story_block(title, digest: StoryDigest, scores: dict):
    fact = html.escape(digest.fact_summary)
    judgment = html.escape(digest.judgment)
    links = "".join(
        f' <a href="{html.escape(str(u))}">[來源]</a>' for u in digest.used_source_urls
    )
    return f"""#### {html.escape(title)}

<span class="score-badge confidence">confidence: {scores['confidence']}</span> <span class="score-badge heat">heat: {scores['heat']}</span>

<div class="fact-block"><strong>事實</strong>：{fact}</div>
<div class="judgment-block"><strong>判斷</strong>：{judgment}{links}</div>
"""


def render_headline_list(stories):
    lines = []
    for s in stories:
        min_tier = min(src["tier"] for src in s["sources"])
        link = s["articles"][0]["link"]
        lines.append(f"- [{html.escape(s['title'])}]({link}) (tier {min_tier}, seen_count={s['seen_count']}) — 觀察中")
    return "\n".join(lines)


def process_category(category, articles, base_dir, timestamp, breaker=None):
    stories = group_stories(articles)
    active_breaker = breaker if breaker is not None else QwenCircuitBreaker()

    deep_blocks = []
    headline_stories = []
    story_records = []

    # Separate stories that need AI vs those that don't
    stories_to_analyze = []
    for fp, story in stories.items():
        tiers = [s["tier"] for s in story["sources"]]
        distinct_sources = len({s["name"] for s in story["sources"]})
        scores = score_story(tiers=tiers, seen_count=story["seen_count"], distinct_sources=distinct_sources)

        if not qualifies_for_deep_analysis(scores):
            headline_stories.append(story)
        else:
            stories_to_analyze.append((fp, story, scores))

    # Process AI stories in parallel with progress bar
    if stories_to_analyze:
        active_breaker.check()
        semaphore = asyncio.Semaphore(QWEN_MAX_PARALLEL)

        async def analyze_story(session, fp, story, scores):
            allowed_urls = {art["link"] for art in story["articles"]}
            prompt = build_prompt_deep(story, allowed_urls)

            raw_response = await run_qwen_async(
                session, prompt, story["title"], semaphore, breaker=active_breaker
            )

            if not raw_response:
                logging.warning("Qwen 無回應，story 降級為速報：%s", story["title"])
                headline_stories.append(story)
                return

            digest, reason = parse_digest(raw_response, allowed_urls)
            if digest is None:
                logging.warning("Story 被丟棄（%s）: %s", reason, story["title"])
                headline_stories.append(story)
                return

            deep_blocks.append(render_story_block(story["title"], digest, scores))
            story_records.append(StoryRecord(
                title=story["title"],
                url=story["articles"][0]["link"] if story["articles"] else None,
                confidence=scores["confidence"],
                heat=scores["heat"],
                fact_summary=digest.fact_summary,
                judgment=digest.judgment,
                used_source_urls=[str(u) for u in digest.used_source_urls],
            ))

        async def run_all():
            async with aiohttp.ClientSession() as session:
                tasks = [
                    asyncio.create_task(analyze_story(session, fp, story, scores))
                    for fp, story, scores in stories_to_analyze
                ]
                try:
                    await asyncio.gather(*tasks)
                except QwenFatalError:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

        asyncio.run(run_all())

    body_parts = []
    if deep_blocks:
        body_parts.extend(deep_blocks)
    else:
        body_parts.append("> 本次無達標深度分析\n")

    if headline_stories:
        body_parts.append("#### 觀察中（未達深度分析門檻）\n\n" + render_headline_list(headline_stories))

    body = "\n\n".join(body_parts)

    watchlist_records = [
        WatchlistItemRecord(
            title=s["title"],
            url=s["articles"][0]["link"],
            tier=min(src["tier"] for src in s["sources"]),
            seen_count=s["seen_count"],
        )
        for s in headline_stories
    ]

    archive = CategoryArchive(
        category=category,
        timestamp=timestamp,
        stories=story_records,
        watchlist=watchlist_records,
        no_signal=len(deep_blocks) == 0,
    )

    file_cat = category.replace("/", "_").replace(" ", "_")
    with open(f"{base_dir}/{file_cat}.json", "w", encoding="utf-8") as f:
        f.write(archive.model_dump_json(indent=2, ensure_ascii=False))

    return body, archive


def summarize_all():
    if not os.path.exists("data/raw_data.json"):
        print("找不到 raw_data.json")
        return

    with open("data/raw_data.json", "r", encoding="utf-8") as f:
        categorized_data = json.load(f)

    timestamp = datetime.datetime.now().strftime('%Y-%m-%d_%H-%M')
    base_dir = f"history/{timestamp}"
    os.makedirs(base_dir, exist_ok=True)

    cat_order = ["Strategy", "Global", "Finance", "Investments", "AI", "Energy", "Technology", "TW Social", "TW News"]
    sorted_categories = sorted(categorized_data.keys(), key=lambda x: cat_order.index(x) if x in cat_order else 999)

    breaker = QwenCircuitBreaker()
    category_bodies = {}
    successful = 0
    total_cats = len(sorted_categories)
    for idx, category in enumerate(sorted_categories, 1):
        articles = categorized_data[category]
        print(f"[{idx}/{total_cats}] 正在處理分類：{category} ({len(articles)} 篇文章)...")
        try:
            body, _archive = process_category(category, articles, base_dir, timestamp, breaker=breaker)
            category_bodies[category] = body
            successful += 1
            print(f"[{idx}/{total_cats}] ✓ {category} 完成")
        except QwenFatalError as e:
            logging.error("Qwen 熔斷器觸發，立即中止摘要流程：%s", e)
            print(f"❌ [FAIL-FAST] Qwen 熔斷器觸發，立即中止摘要流程：{e}", file=sys.stderr)
            shutil.rmtree(base_dir, ignore_errors=True)
            raise
        except Exception as e:
            logging.exception("分類 %s 處理失敗: %s", category, e)
            print(f"[{idx}/{total_cats}] ✗ {category} 失敗：{e}")

    if successful < MIN_CATEGORIES_PER_RUN:
        logging.error("只成功 %d 個分類（門檻 %d），整個 run 作廢並移除 %s", successful, MIN_CATEGORIES_PER_RUN, base_dir)
        shutil.rmtree(base_dir, ignore_errors=True)
        return

    with open("summary.md", "w", encoding="utf-8") as f:
        f.write(f"# 📅 每日情報精選 ({timestamp.replace('_', ' ')})\n\n")
        f.write("> 💡 首頁顯示通過收斂門禁的深度分析（事實/判斷雙區塊 + confidence/heat）。如需完整清單，請點擊各分類下方的『完整深度報告』連結。\n\n")

        for category in sorted_categories:
            if category not in category_bodies:
                continue
            f.write(f"## 🔍 {category}\n")
            f.write(category_bodies[category] + "\n")
            file_cat = category.replace("/", "_").replace(" ", "_")
            anchor = category.replace(" ", "-").replace("/", "-")
            f.write(f"[查看此分類的獨立存檔頁面](./history/{timestamp}/index.html#{anchor})\n\n")


if __name__ == "__main__":
    try:
        summarize_all()
    except QwenFatalError as e:
        print(f"❌ summarizer.py 快速失敗終止：{e}", file=sys.stderr)
        sys.exit(1)
