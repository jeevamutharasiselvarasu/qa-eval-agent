"""The Python models: the 'without AI' engine."""

from app.services import pymodels as m

SQL = """SELECT c.CUSTOMER_ID, UPPER(TRIM(c.CUSTOMER_NAME)) AS CUSTOMER_NAME,
  COALESCE(ROUND(SUM(t.AMOUNT - t.DISCOUNT), 2), 0) AS NET_AMOUNT, COUNT(t.TXN_ID) AS TXN_COUNT
FROM customers c LEFT JOIN transactions t ON t.CUSTOMER_ID = c.CUSTOMER_ID AND t.STATUS = 'COMPLETED' GROUP BY ALL"""


def test_column_names_are_compared_by_their_words_and_abbreviations():
    assert m.name_words("CUST_ID") == ["CUSTOMER", "ID"] and m.name_words("customerName") == ["CUSTOMER", "NAME"]
    for a, b in [("CUST_ID", "CUSTOMER_ID"), ("JOIN_DATE", "JOINED_ON"), ("CUST_NM", "CUSTOMER_NAME"), ("TXN_CNT", "TRANSACTION_COUNT")]:
        assert m.name_score(a, b) >= 0.9, (a, b)
    assert m.name_score("EMAIL", "SEGMENT") < 0.5 and m.name_score("FIRST_NAME", "LAST_NAME") < 0.8
    assert m.best_match("CUST_ID", ["CUSTOMER_ID", "CUSTOMER_NAME", "SEGMENT"])[0] == "CUSTOMER_ID"
    assert m.best_match("CUST_ID", ["CUSTOMER_ID", "CUST_IDENTIFIER"]) is None  # two equally good: a person decides
    assert m.best_match("EMAIL", ["SEGMENT", "AMOUNT"]) is None


def test_the_rule_classifier_sorts_sentences_and_learns_from_confirmed_rules():
    clf = m.RuleClassifier()
    assert clf.predict("Only transactions with STATUS = 'COMPLETED' are included")[0] == "FILTER"
    assert clf.predict("CUSTOMER_ID must be unique in the target")[0] == "UNIQUE_KEY"
    assert clf.predict("The job runs every night at midnight")[0] == "OTHER"
    before = clf.predict("Retain the most recent snapshot for each client")[0]
    for _ in range(3):
        clf.learn("Retain the most recent snapshot for each client", "UNIQUE_KEY")
    assert clf.predict("Retain the most recent snapshot for each client")[0] == "UNIQUE_KEY" != before or before == "UNIQUE_KEY"


def test_proposals_name_a_known_column_and_skip_questions():
    text = (
        "NET_AMOUNT is the sum of AMOUNT minus DISCOUNT.\nOnly completed transactions are included.\n"
        "Can NET_AMOUNT be negative when DISCOUNT exceeds AMOUNT?\nCUSTOMER_ID must be unique.\n"
        "Build CUSTOMER_MASTER from customers and transactions.\nPlease contact the data owner for questions."
    )
    out = m.propose_rules(text, known_columns=["NET_AMOUNT", "CUSTOMER_ID"])
    kinds = {(r["kind"], r["target_column"]) for r in out}
    assert ("DERIVED_COLUMN", "NET_AMOUNT") in kinds and ("UNIQUE_KEY", "CUSTOMER_ID") in kinds and ("FILTER", None) in kinds
    assert not any("?" in r["evidence_quote"] for r in out)  # a question is not a rule
    assert not any("CUSTOMER_MASTER" in (r["target_column"] or "") for r in out)  # not a column of the target
    assert all(r["evidence_quote"] in text for r in out)  # every proposal quotes its sentence


def test_the_sql_explainer_describes_every_output_column():
    text = m.explain_sql(SQL)
    assert "LEFT join on " in text and "(keeping every row of the first table" in text and "one row per group" in text
    assert "• CUSTOMER_ID: copied from c.CUSTOMER_ID" in text
    assert "• CUSTOMER_NAME: upper-cased trimmed c.CUSTOMER_NAME" in text
    assert "• NET_AMOUNT: the sum of (t.AMOUNT minus t.DISCOUNT) rounded to 2 decimal(s), or 0 when that is empty" in text
    assert "• TXN_COUNT: the number of t.TXN_ID" in text
    assert m.explain_sql("SELECT (").startswith("The SQL does not parse")


def test_the_sql_fixer_corrects_names_and_grouping_and_explains_parse_errors():
    code, why = m.fix_sql(
        SQL.replace("t.DISCOUNT", "t.DISCONT"), 'Binder Error: Table "t" does not have a column named "DISCONT"', ["AMOUNT", "DISCOUNT"]
    )
    assert "t.DISCOUNT" in code and "DISCONT" not in code and "closest known column is 'DISCOUNT'" in why
    code, why = m.fix_sql("SELECT FROM_ID, SUM(b) FROM x", 'column "FROM_ID" must appear in the GROUP BY clause', ["FROM_ID", "b"])
    assert "GROUP BY" in code and "ALL" in code
    code, why = m.fix_sql("SELECT ROUND(SUM(b, 2 FROM x", "Parser Error", ["b"])
    assert code == "SELECT ROUND(SUM(b, 2 FROM x" and "brackets do not pair up" in why
    code, why = m.fix_sql("SELECT a FROM x", "something odd", ["a"])
    assert code == "SELECT a FROM x" and why.startswith("No confident fix")


def test_failure_patterns_are_found_in_the_differing_values():
    pats = m.value_patterns(
        [
            {"expected": "100.00", "actual": "99.99"},
            {"expected": "4000", "actual": "40000"},
            {"expected": "-5", "actual": "5"},
            {"expected": "Anita", "actual": "Anita "},
            {"expected": "ASHA RAO", "actual": "Asha Rao"},
            {"expected": "2024-01-05", "actual": "05/01/2024"},
            {"expected": "LONG DESCRIPTION", "actual": "LONG DESC"},
            {"expected": None, "actual": "0"},
        ]
    )
    text = " | ".join(pats)
    for word in (
        "at most 0.01",
        "10 times",
        "opposite sign",
        "leading or trailing spaces",
        "upper/lower case",
        "different format",
        "cut short",
        "0 in the target",
    ):
        assert word in text, word
    assert m.value_patterns([]) == []
