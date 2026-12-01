"""Reine Logik ohne Netz/DB: Normalisierung, Rollen, Verlagsgruppen, Buckets, Filter, CV-Abgleich.
Regeln übernommen aus Comit (`DiscoverRepository.kt`, Stand 01.12.2026)."""

import re
import unicodedata
from dataclasses import dataclass

WRITER_ROLES = {"writer", "story", "script", "plot", "scripter"}
ARTIST_ROLES = {"artist", "penciller", "pencils", "illustrator", "layouts"}
COVER_ROLES = {"cover", "variant cover", "cover artist"}

MANGA_PUBLISHERS = [
    "shueisha", "kodansha", "shogakukan", "square enix", "kadokawa", "hakusensha", "akita shoten",
    "viz", "yen press", "seven seas", "tokyopop", "futabasha", "houbunsha", "naver", "kakao",
]
# Lizenz-/Auslandsverlage: nie automatisch als ComicVine-Treffer nehmen, in Discover nicht als „Indie“
FOREIGN_PUBLISHERS = [
    "panini", "urban comics", "planeta", "ecc ediciones", "ecc", "egmont", "salda", "carlsen",
    "dark horse deutschland", "splitter", "cross cult", "glenat", "glénat", "dargaud", "delcourt",
    "soleil", "casterman", "dupuis", "le lombard", "bao publishing", "rw edizioni", "lion",
    "mythos", "ovni press", "editorial televisa", "smash", "norma editorial", "kana", "pika",
    "ki-oon", "altraverse", "tokyopop gmbh", "j-pop", "star comics", "edizioni bd", "jbc",
]

NON_COMIC_TYPES = ["magazine", "manga", "digital chapter", "manhwa"]
COLLECTED_TYPES = ["trade paperback", "hardcover", "hard cover", "omnibus", "graphic novel", "box set", "tpb"]

STATUS_BY_NAME = {"cancelled": 1, "completed": 2, "hiatus": 3, "ongoing": 4}
STATUS_NAME = {1: "Cancelled", 2: "Completed", 3: "Hiatus", 4: "Ongoing"}


def fold(s: str) -> str:
    """Akzente weg, klein."""
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()


def person_key(name: str) -> str:
    """„Peach MoMoKo“ = „Peach Momoko“ = „peach.momoko“ (wie `personKey` in Comit)."""
    return re.sub(r"[\s.\-'’]", "", fold(name))


def strip_year(name: str) -> str:
    return re.sub(r"\s*\(\d{4}\)\s*$", "", name or "").strip()


def title_key(name: str) -> str:
    s = fold(strip_year(name))
    s = re.sub(r"^the\s+", "", s)
    s = s.replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", s)


def number_sort(number: str | None) -> float | None:
    if not number:
        return None
    m = re.match(r"^\s*(-?\d+(?:\.\d+)?)", number)
    if m:
        return float(m.group(1))
    if number.strip() in ("½", "1/2"):
        return 0.5
    return None


def role_kind(name: str) -> str:
    n = (name or "").lower().strip()
    if n in WRITER_ROLES:
        return "writer"
    if n in ARTIST_ROLES:
        return "artist"
    if n in COVER_ROLES or "cover" in n:
        return "cover"
    return "other"


def publisher_norm(name: str | None) -> str:
    s = fold(name or "")
    s = re.sub(r"\b(comics?|inc|llc|publishing|publications|entertainment|group|ltd|press|books|edition[s]?)\b\.?", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def publisher_group(name: str | None) -> str:
    n = fold(name or "").strip()
    if not n:
        return "indie"
    if any(n.startswith(m) for m in MANGA_PUBLISHERS):
        return "manga"
    if any(n.startswith(f) for f in FOREIGN_PUBLISHERS):
        return "foreign"
    if n.startswith("marvel"):
        return "marvel"
    if n == "dc" or n.startswith("dc comics") or n.startswith("dc ") or n in ("vertigo", "wildstorm"):
        return "dc"
    if n.startswith("image"):
        return "image"
    return "indie"


def is_foreign(name: str | None) -> bool:
    return publisher_group(name) in ("foreign", "manga")


def same_publisher(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    ga, gb = publisher_group(a), publisher_group(b)
    if ga in ("marvel", "dc", "image") or gb in ("marvel", "dc", "image"):
        return ga == gb
    na, nb = publisher_norm(a), publisher_norm(b)
    return bool(na) and bool(nb) and (na == nb or na.startswith(nb) or nb.startswith(na))


def type_is_comic(type_name: str | None) -> bool:
    t = (type_name or "").lower()
    return not any(x in t for x in NON_COMIC_TYPES)


def type_is_single(type_name: str | None) -> bool:
    t = (type_name or "").lower()
    return not any(x in t for x in COLLECTED_TYPES)


@dataclass
class Filters:
    comics_only: bool = True
    single_issues_only: bool = True
    hide_publishers: tuple[str, ...] = ()
    group: str = "all"

    def visible(self, publisher: str | None, type_name: str | None, grp: str | None = None) -> bool:
        pub = (publisher or "").lower()
        if pub and any(h.lower() in pub for h in self.hide_publishers):
            return False
        g = grp or publisher_group(publisher)
        if self.comics_only and (g == "manga" or not type_is_comic(type_name)):
            return False
        if self.single_issues_only and not type_is_single(type_name):
            return False
        if self.group != "all":
            if self.group == "indie":
                if g in ("marvel", "dc", "image", "foreign", "manga"):
                    return False
            elif g != self.group:
                return False
        return True


def bucket(issues_by_creator: int, series_total: int) -> int:
    """Wie wichtig ist die Prüfung? 0 echter Run, 1 One-Shot/Zweiteiler, 2 Rest, 9 vermutlich Variant-Cover."""
    total = max(series_total or issues_by_creator, 1)
    ratio = issues_by_creator / total
    if (issues_by_creator == 1 and total >= 3) or (issues_by_creator <= 3 and ratio < 0.3):
        return 9
    if issues_by_creator >= 2 and ratio >= 0.5:
        return 0
    if total <= 2:
        return 1
    return 2


@dataclass
class CvCandidate:
    cv_id: int
    title: str
    year: int | None
    publisher: str | None
    issue_count: int | None
    image: str | None = None
    kapowarr_id: int | None = None


def cv_score(c: CvCandidate, title: str, year: int | None, publisher: str | None, issue_count: int | None) -> int:
    """Wie gut passt ein ComicVine-Treffer zur Metron-Serie? <0 = nie automatisch, ≥100 = sicher."""
    if is_foreign(c.publisher) and not is_foreign(publisher):
        return -100
    s = 0
    if title_key(c.title) == title_key(title):
        s += 50
    else:
        return -10
    if year and c.year:
        if c.year == year:
            s += 30
        elif abs(c.year - year) == 1:
            s += 5
        else:
            return -5
    if publisher and c.publisher:
        if same_publisher(c.publisher, publisher):
            s += 30
        else:
            return -5
    if issue_count and c.issue_count:
        a, b = issue_count, c.issue_count
        if abs(a - b) <= max(5, 0.5 * max(a, b)):
            s += 5
        else:
            s -= 20
    return s


def pick_cv(cands: list[CvCandidate], title: str, year: int | None, publisher: str | None, issue_count: int | None):
    """→ (eindeutiger Treffer oder None, sortierte Kandidaten mit Score)."""
    scored = sorted(((cv_score(c, title, year, publisher, issue_count), c) for c in cands), key=lambda x: -x[0])
    good = [c for s, c in scored if s >= 100]
    return (good[0] if len(good) == 1 else None), scored
