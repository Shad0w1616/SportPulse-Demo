from datetime import date

from app.news.normalize import Article, words


def story_key(article: Article, sport_id: int) -> tuple[int, str, date]:
    """Exact normalized headline within a sport and UTC publication day."""
    return sport_id, words(article.headline), article.published_at.date()


def classify_duplicate(*, url_seen: bool, story_seen: bool) -> str:
    if url_seen:
        return "exact_url_duplicate"
    if story_seen:
        return "same_story"
    return "canonical"
