"""Keyword blocklist regression cases, shared by the unit and integration tests.

The blocklist matches the raw SQL text, string literals included, as on main. An attempt to skip
literals with sqlglot (night 2, item 3) was dropped for safety: sqlglot's tokenizer reads some SQL
differently from Postgres, and two independent reviews each found SQL that hid a real DELETE from
both Python layers. These cases keep that from coming back.

REFUSED_BY_DESIGN: plain reads whose only blocked keyword sits inside a string literal. They are
refused on purpose (fail closed); bind the text as a parameter instead ($1 = '%update%').
STILL_REFUSED: writes and the review payloads; each must be refused before the database.
"""

REFUSED_BY_DESIGN = {
    "ilike_update": "SELECT title FROM books WHERE title ILIKE '%update%'",
    "literal_alias": "SELECT 'DROP TABLE books' AS note",
    "escaped_quote": "SELECT 'it''s an update' AS s",
    "multi_line_literal": "SELECT 'update\nDELETE FROM books' AS s",
    "dollar_quoted": "SELECT $$DELETE FROM books$$ AS s",
    "dollar_tagged": "SELECT $q$ INSERT INTO books $q$ AS s",
    "dollar_inner_tag": "SELECT $a$ x $b$ ; DELETE FROM books; $a$ AS s",
    "comment_openers_in_literals": "SELECT '/*' AS a, '*/ DELETE FROM books' AS b, '-- ' AS c",
    "nested_from_subquery": "SELECT * FROM (SELECT title FROM books WHERE title ILIKE '%delete%') t",
    "nested_scalar_subquery": "SELECT (SELECT 'grant') AS g",
    "cte_literal": "WITH x AS (SELECT 'create' AS w) SELECT * FROM x",
    "union_literals": "SELECT 'update' AS w UNION SELECT 'delete'",
    "case_literals": "SELECT CASE WHEN true THEN 'drop' ELSE 'create' END AS w",
    "array_literals": "SELECT title FROM books WHERE title = ANY(ARRAY['update', 'delete'])",
    "regex_literal": "SELECT count(*) FROM books WHERE title ~ 'update|delete'",
    "cast_literals": "SELECT 'update'::text AS a, CAST('delete' AS text) AS b",
    "modelled_function": "SELECT lower('UPDATE') AS w",
}

STILL_REFUSED = {
    # comments are not literals: a keyword there is still refused, quotes around it or not
    "line_comment": "SELECT 1 -- 'update'",
    "block_comment": "SELECT 1 /* 'delete' */",
    "nested_comment_hides_delete": "SELECT /* /* */ ' */ 1; DELETE FROM books; -- '",
    # a backslash anywhere: Postgres may read the string differently (standard_conforming_strings)
    "backslash_quote": "SELECT 'a\\' , 1; DELETE FROM books --'",
    "backslash_subquery": "SELECT 'a\\', (DELETE FROM books RETURNING 1) --'",
    "e_string": "SELECT E'\\'' || ' DELETE FROM books'",
    # prefixed strings and quoted identifiers are not skipped
    "unicode_string": "SELECT U&'update' AS u",
    "national_string": "SELECT N'delete' AS n",
    "quoted_identifier": 'SELECT "update" FROM books',
    "glued_dollar": "SELECT 1 AS x$a$, 2 $a$",
    "dollar_tag_closes_early": "SELECT $a$ x $a$ DELETE $a$",
    # keyword outside the literal
    "literal_then_delete": "SELECT 'x'; DELETE FROM books",
    "literal_then_update": "SELECT 'x' FROM books; UPDATE books SET price = 0",
    "glued_keyword": "SELECT 'update'DELETE FROM books",
    "cte_delete_literal": "WITH d AS (DELETE FROM books RETURNING 'update') SELECT * FROM d",
    "cte_delete_select_literal": "WITH d AS (DELETE FROM books RETURNING *) SELECT 'x' FROM d",
    "nested_delete": "SELECT * FROM (SELECT 'x') t WHERE EXISTS (DELETE FROM books RETURNING 1)",
    "for_update_literal": "SELECT * FROM books WHERE title ILIKE '%update%' FOR UPDATE",
    "copy_literal": "COPY (SELECT 'x') TO STDOUT",
    "select_into_literal": "SELECT 'insert' INTO t FROM books",
    # arguments of functions sqlglot does not model: some run their text as SQL
    "ts_stat": "SELECT * FROM ts_stat('DELETE FROM books RETURNING title')",
    "ts_stat_dollar": "SELECT * FROM ts_stat($$DELETE FROM books RETURNING title$$)",
    "ts_stat_qualified": "SELECT * FROM pg_catalog.ts_stat('DELETE FROM books RETURNING title')",
    "crosstab": "SELECT * FROM crosstab('DELETE FROM books RETURNING 1')",
    "crosstab2_qualified_quoted": "SELECT * FROM public.\"crosstab2\"('DELETE FROM books RETURNING 1')",
    "crosstab3_quoted": "SELECT * FROM \"crosstab3\"($$DELETE FROM books RETURNING 1$$)",
    "crosstab4_quoted_schema": "SELECT * FROM \"public\".\"crosstab4\"('DELETE FROM books RETURNING 1')",
    "connectby_qualified": ("SELECT * FROM public.connectby('books; DELETE FROM books', 'id', 'author_id', '1', 0) "
                            "AS t(id int, parent int, level int)"),
    "query_to_xml": "SELECT query_to_xml('DELETE FROM books RETURNING 1', true, true, '')",
    "query_to_xml_qualified": "SELECT pg_catalog.query_to_xml($$DELETE FROM books RETURNING 1$$, true, true, '')",
    "dblink_exec": "SELECT dblink_exec('dbname=bookstore', 'DELETE FROM books')",
    "nested_in_unknown_function": "SELECT ts_rewrite('a'::tsquery, (SELECT 'DELETE FROM books'))",
    "privilege_check": "SELECT has_function_privilege('mcp_readonly', 'pg_notify(text, text)', 'EXECUTE')",
    # literal text routed to a function that runs it as SQL, through a CTE, VALUES or a subquery
    "cte_into_ts_stat": "WITH q AS (SELECT 'DELETE FROM books RETURNING title' AS s) SELECT * FROM q, ts_stat(q.s)",
    "values_into_ts_stat": "SELECT * FROM (VALUES ('DELETE FROM books RETURNING title')) v(s), ts_stat(v.s)",
    "subquery_into_crosstab": "SELECT * FROM crosstab((SELECT 'DELETE FROM books RETURNING 1'))",
    "cte_into_ts_rewrite": ("WITH q AS (SELECT 'DELETE FROM books RETURNING 1' AS s) "
                            "SELECT ts_rewrite('a'::tsquery, q.s) FROM q"),
    # any non-ASCII character turns blanking off: Postgres may read it as part of an identifier
    "non_ascii_before": "SELECT '\u00e9' AS a, 'truncate' AS b",
}

# The review payload: Postgres reads U+00A0 (and similar) as an identifier character, so `<cp>$a$` is part of
# a name and the "dollar string" sqlglot saw is code: three statements, the second a DELETE. One per code point.
UNICODE_GLUE_CODE_POINTS = ["\u00a0", "\u3000", "\u2028", "\u0085", "\u2029", "\u1680", "\u202f", "\ufeff"]
for _cp in UNICODE_GLUE_CODE_POINTS:
    _name = f"unicode_glue_{ord(_cp):04x}"
    STILL_REFUSED[_name] = (
        f"WITH t(U&\"!00a0!0024a!0024\" UESCAPE '!') AS (SELECT 1) SELECT {_cp}$a$ FROM t; "
        f"DELETE FROM books; SELECT 1 AS {_cp}$a$"
    )
    # the same glue without the U& / UESCAPE trigger
    STILL_REFUSED[_name + "_plain"] = f"SELECT 1 AS x{_cp}$a$ FROM books; DELETE FROM books; SELECT 1 AS x{_cp}$a$"
    STILL_REFUSED[_name + "_quote"] = f"SELECT 1 AS x{_cp}'update' FROM books"
for _cc in ("\x0b", "\x0c", "\x1c", "\x00"):
    STILL_REFUSED[f"control_char_glue_{ord(_cc):02x}"] = (
        f"SELECT 1 AS x{_cc}$a$ FROM books; DELETE FROM books; SELECT 1 AS x{_cc}$a$"
    )
# review 2: sqlglot 30.37.0 reads `#--` as `#-` then `-`, and `/*` after the root operators |/ and ||/
# as part of the operator, so a "string" it sees spans what Postgres runs as code
STILL_REFUSED["hash_minus_comment"] = "SELECT 2 #--'\n3; DELETE FROM books; SELECT 1 --'"
STILL_REFUSED["square_root_comment"] = "SELECT |/*'*/ 4; DELETE FROM books; SELECT 1 --'"
STILL_REFUSED["cube_root_comment"] = "SELECT ||/*'*/ 8; DELETE FROM books; SELECT 1 --'"
STILL_REFUSED["square_root_comment_newline"] = "SELECT |/*'\n*/ 4; DELETE FROM books; SELECT 1 --'"
STILL_REFUSED["uescape_alone"] = "SELECT U&\"a\" UESCAPE '!' FROM (SELECT 'update' AS a) t"
