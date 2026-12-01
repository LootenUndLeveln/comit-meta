from app.logic import CvCandidate, Filters, bucket, person_key, pick_cv, publisher_group, role_kind, title_key


def test_person_key():
    assert person_key("Peach MoMoKo") == person_key("Peach Momoko") == person_key("peach.momoko")
    assert person_key("José Luis García-López") == person_key("Jose Luis Garcia Lopez")


def test_title_key():
    assert title_key("The Amazing Spider-Man (2022)") == title_key("Amazing Spider-Man")
    assert title_key("Batman & Robin") == title_key("Batman and Robin")


def test_publisher_group():
    assert publisher_group("Marvel") == "marvel"
    assert publisher_group("DC Comics") == "dc"
    assert publisher_group("Image") == "image"
    assert publisher_group("BOOM! Studios") == "indie"
    assert publisher_group("Panini France") == "foreign"
    assert publisher_group("Shueisha") == "manga"


def test_role_kind():
    assert role_kind("Writer") == "writer"
    assert role_kind("Penciller") == "artist"
    assert role_kind("Variant Cover") == "cover"
    assert role_kind("Editor") == "other"


def test_bucket():
    assert bucket(1, 20) == 9      # ein Variant-Cover in einer langen Serie
    assert bucket(3, 40) == 9
    assert bucket(12, 12) == 0     # ganzer Run
    assert bucket(1, 1) == 1       # One-Shot
    assert bucket(5, 15) == 2


def test_filters():
    f = Filters(True, True, ("Shueisha",), "all")
    assert f.visible("Marvel", "Single Issue")
    assert not f.visible("Marvel", "Trade Paperback")
    assert not f.visible("Shueisha", "Single Issue")
    assert not f.visible("Some Mag Co", "Magazine")
    assert Filters(group="indie").visible("BOOM! Studios", "Single Issue")
    assert not Filters(group="indie").visible("Marvel", "Single Issue")
    assert not Filters(group="indie").visible("Panini France", "Single Issue")


def test_cv_panini_france_never_auto():
    """Der Fall vom 30.11.: gleicher Titel/Jahr, aber französische Ausgabe."""
    cands = [
        CvCandidate(1001, "Ultimate Spider-Man", 2024, "Panini France", 18),
        CvCandidate(1002, "Ultimate Spider-Man", 2024, "Marvel", 22),
    ]
    pick, scored = pick_cv(cands, "Ultimate Spider-Man", 2024, "Marvel", 22)
    assert pick is not None and pick.cv_id == 1002
    assert scored[-1][1].cv_id == 1001 and scored[-1][0] < 0


def test_cv_only_foreign_gives_no_pick():
    cands = [CvCandidate(1001, "Ultimate Spider-Man", 2024, "Panini France", 18)]
    pick, _ = pick_cv(cands, "Ultimate Spider-Man", 2024, "Marvel", 22)
    assert pick is None


def test_cv_two_good_gives_choice():
    cands = [
        CvCandidate(1, "Saga", 2012, "Image", 66),
        CvCandidate(2, "Saga", 2012, "Image Comics", 66),
    ]
    pick, _ = pick_cv(cands, "Saga", 2012, "Image", 66)
    assert pick is None
