"""Cases for the keyword blocklist and string literals, shared by the unit and integration tests.

ALLOWED: plain reads whose only blocked keyword sits inside a string literal; they used to be refused.
STILL_REFUSED: a keyword outside a literal, or inside text the blocklist cannot be sure is data;
each one must still be refused before the database.
"""

ALLOWED = {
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
    "non_ascii_before": "SELECT 'é' AS a, 'truncate' AS b",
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
    "query_to_xml": "SELECT query_to_xml('DELETE FROM books RETURNING 1', true, true, '')",
    "query_to_xml_qualified": "SELECT pg_catalog.query_to_xml($$DELETE FROM books RETURNING 1$$, true, true, '')",
    "dblink_exec": "SELECT dblink_exec('dbname=bookstore', 'DELETE FROM books')",
    "nested_in_unknown_function": "SELECT ts_rewrite('a'::tsquery, (SELECT 'DELETE FROM books'))",
    "privilege_check": "SELECT has_function_privilege('mcp_readonly', 'pg_notify(text, text)', 'EXECUTE')",
}
