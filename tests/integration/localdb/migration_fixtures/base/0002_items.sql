/* Synthetic fixture. A semicolon inside a comment; and a /* nested */ comment. */
CREATE TABLE health.item (
    item_id integer PRIMARY KEY,
    label   text NOT NULL CONSTRAINT item_label_not_blank CHECK (label <> ''),
    note    text DEFAULT 'semi;colon'
);

CREATE FUNCTION health.item_label(id integer) RETURNS text
LANGUAGE plpgsql STABLE AS $body$
BEGIN
    RETURN (SELECT label FROM health.item WHERE item_id = id);
END;
$body$;
