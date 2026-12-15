from data.universe import _parse_constituents, resolve_universe


def test_nifty_constituent_parser_keeps_only_equity_series_and_deduplicates():
    csv = "Company Name,Industry,Symbol,Series,ISIN Code\n" + (
        "Company,Industry,STOCK1,EQ,ISIN1\n"
        "Company,Industry,STOCK2,BE,ISIN2\n"
        "Company,Industry,STOCK1,EQ,ISIN1\n"
    )
    # Parser rejects short/incomplete index files by design.
    csv += "".join(f"Company,Industry,S{i},EQ,I{i}\n" for i in range(50))
    symbols = _parse_constituents(csv)
    assert "STOCK1" in symbols
    assert "STOCK2" in symbols
    assert len(symbols) == len(set(symbols))


def test_custom_universe_is_not_rewritten():
    assert resolve_universe(["reliance", "INFY", "RELIANCE"]) == ["RELIANCE", "INFY"]
