-- Synthetic fixture.
CREATE TABLE health.item_tag (
    item_id integer NOT NULL REFERENCES health.item (item_id),
    tag     text NOT NULL,
    PRIMARY KEY (item_id, tag)
);
CREATE UNIQUE INDEX item_tag_lower_uq ON health.item_tag (item_id, lower(tag));
