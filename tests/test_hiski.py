from __future__ import annotations

from suku_mcp import hiski


def test_hiski_candidate_bases_and_swap() -> None:
    bases = hiski._hiski_candidate_bases()
    assert bases[0] == "https://hiski.genealogia.fi/hiski"
    assert "https://hiski.w1.fi/hiski" in bases

    custom = hiski._hiski_candidate_bases("https://custom.example/hiski/")
    assert custom[0] == "https://custom.example/hiski"

    swapped = hiski._swap_hiski_base(
        "https://hiski.genealogia.fi/hiski?fi+0115",
        "https://hiski.w1.fi/hiski",
    )
    assert swapped == "https://hiski.w1.fi/hiski?fi+0115"


def test_hiski_outage_detection() -> None:
    assert hiski._looks_like_hiski_outage(
        "Varapalvelin: https://hiski.w1.fi/hiski".encode("utf-8")
    )
    assert not hiski._looks_like_hiski_outage(
        "2 tapahtumaa löytyi. <table border=1></table>".encode("utf-8")
    )


def test_hiski_query_encoding_iso_8859_1(monkeypatch, tmp_path) -> None:
    captured_urls: list[str] = []

    def fake_get(url: str, **kwargs) -> str:
        captured_urls.append(url)
        return "<html><body>Näillä hakuehdoilla ei löytynyt yhtään tapahtumia.</body></html>"

    monkeypatch.setattr(hiski, "_cached_hiski_get", fake_get)
    result = hiski.search(
        "0115",
        cache=None,  # type: ignore[arg-type]
        book="vihityt",
        person1_first="Jöran",
        village="Töysä",
    )
    assert len(captured_urls) == 1
    assert "ietunimi=J%F6ran" in captured_urls[0]
    assert "ikyla=T%F6ys%E4" in captured_urls[0]
    assert result["query_url"] == captured_urls[0]
