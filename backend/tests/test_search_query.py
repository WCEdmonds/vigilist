"""Tests for the full-text search query builder.

build_tsquery output is passed to Postgres to_tsquery() as a bound
parameter — these tests guard two invariants:
1. No input can smuggle quotes/backslashes into the output (defense in
   depth on top of the bound parameter).
2. The output is always a syntactically valid tsquery expression
   (no dangling operators), so arbitrary user input can never 500 a search.
"""

import random
import string

from app.services.search import build_tsquery


def test_basic_words_joined_with_and():
    assert build_tsquery("breach of contract") == "breach & of & contract"


def test_quoted_phrase():
    assert build_tsquery('"breach of contract"') == "(breach <-> of <-> contract)"


def test_boolean_operators():
    assert build_tsquery("settlement AND smith OR jones") == "settlement & smith | jones"


def test_prefix_wildcard():
    assert build_tsquery("deposition* AND damage*") == "deposition:* & damage:*"


def test_not_prefixes_operand():
    assert build_tsquery("NOT privileged") == "!privileged"
    assert build_tsquery("smith NOT jones") == "smith & !jones"


def test_apostrophes_stripped():
    # A quote in a lexeme used to break the tsquery string entirely.
    # The index splits "O'Brien" into "o" + "brien" (Postgres' parser does),
    # so the query must look for that pair, not the never-indexed "obrien".
    assert build_tsquery("O'Brien") == "(o <-> brien)"


def test_sql_injection_characters_removed():
    out = build_tsquery("'; DROP TABLE documents; --")
    assert "'" not in out
    assert ";" not in out
    assert out == "drop & table & documents"


def test_dangling_operators_dropped():
    assert build_tsquery("foo AND") == "foo"
    assert build_tsquery("AND foo") == "foo"
    assert build_tsquery("OR") == ""
    assert build_tsquery("NOT") == ""


def test_punctuation_only_tokens_dropped():
    assert build_tsquery("!!! - ()") == ""


def test_hyphenated_words_preserved():
    assert build_tsquery("covid-19") == "covid-19"


def test_raw_tsquery_operators_stripped_from_lexemes():
    # Users typing raw & | ! chars must not produce operator injection.
    assert build_tsquery("a & b | c") == "a & b & c"


def test_fuzz_no_quotes_or_backslashes():
    rng = random.Random(42)
    for _ in range(500):
        s = "".join(rng.choice(string.printable) for _ in range(rng.randint(1, 40)))
        out = build_tsquery(s)
        assert "'" not in out
        assert "\\" not in out
        # No dangling binary operators at either end
        assert not out.startswith(("&", "|"))
        assert not out.endswith(("&", "|", "!"))


def test_email_address_becomes_a_phrase_of_its_parts():
    # The index stores addresses split at "@" and "." (see the
    # documents_search_vector trigger), so a typed address or domain matches.
    assert build_tsquery("john.smith@acme.com") == "(john <-> smith <-> acme <-> com)"
    assert build_tsquery("acme.com") == "(acme <-> com)"
    assert build_tsquery("from acme.com") == "from & (acme <-> com)"


def test_split_token_keeps_trailing_wildcard():
    assert build_tsquery("acme.co*") == "(acme <-> co:*)"


def test_bates_number_is_one_lexeme():
    assert build_tsquery("ACME001044") == "acme001044"


def test_phrase_splits_addresses_too():
    assert build_tsquery('"wrote to bob@acme.com"') == "(wrote <-> to <-> bob <-> acme <-> com)"


def test_dates_and_times_match_how_postgres_indexes_them():
    # Postgres keeps "5/18" and "05/18/2023" whole but splits "7:00" and
    # "22–23" into separate numbers; the query must do the same.
    assert build_tsquery("Marisol 5/18") == "marisol & 5/18"
    assert build_tsquery("05/18/2023") == "05/18/2023"
    assert build_tsquery("7:00") == "(7 <-> 00)"
    assert build_tsquery("April 22–23") == "april & (22 <-> 23)"


def test_trailing_punctuation_does_not_make_a_phrase():
    assert build_tsquery("yard, schedule;") == "yard & schedule"


def test_only_uppercase_operators_are_operators():
    # "did not stop" in a pasted subject is words, not a NOT clause.
    assert build_tsquery("motor did not stop") == "motor & did & not & stop"
    assert build_tsquery("salt and pepper or not") == "salt & and & pepper & or & not"
    assert build_tsquery("smith NOT jones") == "smith & !jones"
