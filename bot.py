import json
import os
import re
import sys
import time
import feedparser
import requests
from google import genai
from google.genai import types
from google.genai.errors import ServerError

# 1. Configure your tech RSS feeds
RSS_FEEDS = [
    "https://hnrss.org/frontpage?points=150",  # High-signal Hacker News stories
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/index.xml",
    "https://aws.amazon.com/blogs/aws/feed/",
]

HISTORY_FILE = "history.json"
LAST_POSTED_LINK_FILE = "last_posted_link.txt"
DISCORD_CONTENT_LIMIT = 2000


def _require_env(name):
    # .strip() guards against a stray trailing newline/space when a secret
    # gets pasted into GitHub Actions — that's enough to make Discord 401.
    value = (os.environ.get(name) or "").strip()
    if not value:
        print(f"Missing required env var: {name}")
        sys.exit(1)
    return value


GEMINI_API_KEY = _require_env("GEMINI_API_KEY")
DISCORD_WEBHOOK_URL = _require_env("DISCORD_WEBHOOK_URL")

# 2. Customize your voice & rules here
# POST_STYLE controls the opening rule. "statement" (default) shares a take.
# "question" poses one sharp pointed question. "discussion" poses a broad
# open-ended question meant to start a comment thread. The workflow sets
# this env var based on which cron schedule fired the run.
POST_STYLE = os.environ.get("POST_STYLE", "statement").strip().lower()

_STYLE_RULES = {
    "statement": (
        "- Share a grounded opinion, practical takeaway, or builder advice—"
        "never a generic news summary."
    ),
    "question": (
        "- Ask ONE sharp, specific question tied directly to this headline "
        "that makes builders stop and think (a tradeoff, a hidden cost, what "
        "happens next, what they'd actually do differently)—never a generic "
        "\"thoughts?\" / yes-or-no filler question, and never a statement "
        "with a question mark glued on the end."
    ),
    "discussion": (
        "- This post is meant to start a discussion thread, not deliver a take. "
        "Frame the news in one short line, then ask a genuinely open-ended "
        "question with no single right answer—something readers can only "
        "answer from their own experience or opinion, inviting them to reply. "
        "Never a yes/no question, never a question with an obvious answer, "
        "never \"thoughts?\" on its own."
    ),
}

_STYLE_EXAMPLES = {
    "statement": [
        "Most teams don't have a scaling problem, they have a caching and database indexing problem wrapped in microservices.",
        "Everyone is obsessed with bigger models when 80% of production apps just need lower latency and predictable JSON outputs.",
        "Best way to learn cloud architecture isn't watching another 10-hour course, it's breaking a live deployment and fixing the IAM permissions yourself.",
    ],
    "question": [
        "if your CI pipeline went down for a day, how many of your teammates could actually deploy by hand?",
        "everyone's benchmarking model accuracy, but who's benchmarking what happens when the API rate-limits you mid-request?",
        "how much of your stack's complexity is solving a real problem versus just matching what the last job interview asked about?",
    ],
    "discussion": [
        "another framework promising to kill boilerplate. what's the last tool you adopted that actually delivered on that promise, and what did it quietly cost you?",
        "cloud bill season again. what's the one line item in your infra spend that still doesn't make sense to you?",
        "another \"AI replaces junior devs\" headline. what's a skill you think juniors should still learn the hard way, no shortcuts?",
    ],
}

_style_key = POST_STYLE if POST_STYLE in _STYLE_RULES else "statement"

_NO_AI_TELLS_RULES = """\
- Never use an em dash or en dash (— or –). Use a period, comma, or just "and"/"but" instead.
- Never use a "not X, it's Y" / "not just X but Y" contrast construction.
- No bolded words, no title-case phrases, no emoji, no hashtag-as-punctuation.
- Never open with a staging phrase like "here's the thing", "let's be honest", "honestly?", "real talk".
- No forced rule-of-three lists (three examples, three adjectives in a row) if two would say it just as well.
- No inflated-importance words: game-changer, revolutionary, groundbreaking, crucial, pivotal, robust, landscape, delve, underscores, testament, bolstered, meticulous, vibrant, tapestry.
- No closer sentence that just restates the point you already made ("that's the real win", "that's what matters").
- Write it the way you'd actually type it fast to a friend, not like a LinkedIn post."""

SYSTEM_PROMPT = f"""
You write short, sharp X (Twitter) posts in my exact voice reacting to tech news.

RULES:
{_STYLE_RULES[_style_key]}
- Keep the post body itself strictly under 230 characters, so the whole thing (body + hashtags) stays under 280.
- End with 1 to 3 relevant hashtags derived from the actual topic/companies/tech named in the headline (e.g. #AWS, #AI, #OpenSource)—never generic filler tags like #tech or #news, never more than 3.
- No emojis, no AI hype words (e.g., game-changer, revolutionary, wild, insane, delve, buckle up).
- Never start with "Just saw", "Interesting", "Big news", or "Here's why".
- Write in lowercase or normal conversational casing, matching the examples below.
- Output ONLY the final post text (body + hashtags), nothing else.

{_NO_AI_TELLS_RULES}

MY VOICE EXAMPLES:
- {_STYLE_EXAMPLES[_style_key][0]}
- {_STYLE_EXAMPLES[_style_key][1]}
- {_STYLE_EXAMPLES[_style_key][2]}
"""


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_history(history):
    # Keep the last 300 URLs so the file stays tiny
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history[-300:], f, indent=2)


def _clean_summary(raw):
    # RSS summaries often carry HTML tags/entities. Strip tags, trim.
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:600]


def get_fresh_article(seen_urls):
    for feed_url in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_url)
        except Exception as e:
            print(f"Feed fetch failed ({feed_url}): {e}")
            continue

        if feed.get("bozo") and not feed.entries:
            print(f"Feed unreadable, skipping ({feed_url}): {feed.get('bozo_exception')}")
            continue

        for entry in feed.entries[:10]:
            link = entry.get("link", "").strip()
            if link and link not in seen_urls:
                title = entry.get("title", "").strip()
                summary = _clean_summary(entry.get("summary", ""))
                return {"title": title, "summary": summary, "link": link}
    return None


# Gemini intermittently 503s a given model under high demand (a known,
# widely-reported issue, even on paid tiers) independent of anything this
# bot does. Retry each model a few times, then fall back to a different
# model entirely rather than failing the whole run.
GEMINI_MODELS = ["gemini-3.6-flash", "gemini-3.8-flash"]
GEMINI_MAX_RETRIES = 3
GEMINI_RETRY_BACKOFF_SECONDS = 20  # doubled each retry, per model


def _strip_ai_tells(text):
    # Backstop in case the model ignores the prompt's no-dash/no-bold rules.
    text = text.replace("—", ", ").replace("–", ", ")
    text = text.replace("**", "")
    text = re.sub(r",\s*,", ",", text)  # collapse a ", ," left by a replaced dash
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text


def generate_take(article):
    client = genai.Client(api_key=GEMINI_API_KEY)
    user_prompt = (
        f"News Headline: {article['title']}\n"
        f"Context: {article['summary']}\n\n"
        "Write one sharp, human-sounding X post with my take or advice on this:"
    )

    last_err = None
    for model in GEMINI_MODELS:
        for attempt in range(1, GEMINI_MAX_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        temperature=0.8,
                    ),
                )
                text = (response.text or "").strip().strip('"')
                if not text:
                    raise RuntimeError("Gemini returned empty text")
                return _strip_ai_tells(text)
            except ServerError as e:
                # 503/UNAVAILABLE = model overloaded, usually transient. Retry with backoff.
                last_err = e
                if attempt < GEMINI_MAX_RETRIES:
                    wait = GEMINI_RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
                    print(f"Gemini server error on {model} (attempt {attempt}/{GEMINI_MAX_RETRIES}): {e}. Retrying in {wait}s.")
                    time.sleep(wait)
                else:
                    print(f"{model} still unavailable after {GEMINI_MAX_RETRIES} attempts.")

    raise last_err


def send_to_discord(article, post_text):
    title = article["title"]
    # Putting the draft inside a code block makes it one-tap copyable on mobile
    content = (
        f"**Source:** [{title}](<{article['link']}>)\n"
        f"**Ready to post ({len(post_text)} chars):**\n"
        f"```\n{post_text}\n```"
    )
    if len(content) > DISCORD_CONTENT_LIMIT:
        # Headline overflow shouldn't ever drop the actual post draft.
        overflow = len(content) - DISCORD_CONTENT_LIMIT
        title = title[: max(0, len(title) - overflow - 1)].rstrip() + "…"
        content = (
            f"**Source:** [{title}](<{article['link']}>)\n"
            f"**Ready to post ({len(post_text)} chars):**\n"
            f"```\n{post_text}\n```"
        )

    res = requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=15)
    res.raise_for_status()


def main():
    history = load_history()
    article = get_fresh_article(set(history))

    if not article:
        print("No new articles found.")
        return

    try:
        post_text = generate_take(article)
        send_to_discord(article, post_text)
    except Exception as e:
        # Don't mark the article as seen if we never actually delivered it —
        # otherwise a flaky Gemini/Discord call permanently skips that story.
        print(f"Failed to process article ({article['link']}): {e}")
        sys.exit(1)

    history.append(article["link"])
    save_history(history)

    # Surface just the newly-posted link for the workflow's history-save step.
    # With 5 runs/day, two runs can land close together and race on pushing
    # history.json — the workflow uses this file to merge in this one URL
    # against whatever the other run already pushed, instead of fighting
    # over a full JSON diff.
    with open(LAST_POSTED_LINK_FILE, "w", encoding="utf-8") as f:
        f.write(article["link"])

    print(f"Sent draft for: {article['title']}")


if __name__ == "__main__":
    main()
