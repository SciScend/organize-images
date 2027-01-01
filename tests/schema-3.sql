-- A database of version 3, written by the code of that version. All names and texts are invented.
BEGIN TRANSACTION;
CREATE TABLE content (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    size     INTEGER NOT NULL,
    mtime    REAL NOT NULL,
    hash     TEXT NOT NULL
);
CREATE TABLE embeddings (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    model    TEXT NOT NULL,
    mtime    REAL NOT NULL,
    vec      BLOB NOT NULL
);
INSERT INTO "embeddings" VALUES(2,'fake',5.5,X'003C0000');
CREATE TABLE image_tags (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE, source TEXT NOT NULL DEFAULT 'manual', score REAL, note TEXT, was TEXT,
    PRIMARY KEY (image_id, tag_id)
);
INSERT INTO "image_tags" VALUES(1,1,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(3,2,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(1,2,'text',0.6,'x',NULL);
CREATE TABLE images (
    id      INTEGER PRIMARY KEY,
    path    TEXT UNIQUE NOT NULL,
    name    TEXT NOT NULL,
    size    INTEGER NOT NULL,
    mtime   REAL NOT NULL,
    width   INTEGER,
    height  INTEGER,
    taken   TEXT,
    missing INTEGER NOT NULL DEFAULT 0,
    rotation INTEGER NOT NULL DEFAULT 0,  -- degrees clockwise, set by the user; the file is not changed
    kind    TEXT NOT NULL DEFAULT 'photo',   -- 'photo', 'document' or 'other', see kinds.py
    kind_by TEXT NOT NULL DEFAULT ''         -- 'manual': set by the user, never changed automatically
);
INSERT INTO "images" VALUES(1,'/sample/pics/dogovor.jpg','dogovor.jpg',101,5.5,40,30,NULL,0,0,'document','auto');
INSERT INTO "images" VALUES(2,'/sample/pics/kuche.jpg','kuche.jpg',102,5.5,40,30,NULL,0,0,'photo','manual');
INSERT INTO "images" VALUES(3,'/sample/pics/smetka.jpg','smetka.jpg',103,5.5,40,30,NULL,0,0,'document','auto');
INSERT INTO "images" VALUES(4,'/sample/pics/gone.jpg','gone.jpg',104,5.5,40,30,NULL,1,0,'document','auto');
CREATE TABLE ocr (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    mtime    REAL NOT NULL,
    text     TEXT NOT NULL,
    norm     TEXT NOT NULL,
    file_mtime REAL,  -- set when the text comes from a .md file (see ocr.py), which Tesseract never overwrites
    review   INTEGER NOT NULL DEFAULT 0,  -- the .md file asks for its text to be checked by hand
    tags     TEXT NOT NULL DEFAULT '',  -- tags chosen by who read the text, from the .md file
    tags_by  TEXT  -- the model that chose them; NULL when the file has not been asked for tags yet
);
INSERT INTO "ocr" VALUES(1,5.5,'Договор за наем на лодка','договор за наем на лодка',7.0,0,'наем','Opus-5.6');
INSERT INTO "ocr" VALUES(3,5.5,'Сметка за ток 12,50 лв','сметка за ток 12,50 лв',NULL,0,'',NULL);
INSERT INTO "ocr" VALUES(4,5.5,'Протокол от събрание','протокол от събрание',NULL,0,'',NULL);
CREATE TABLE ocr_requests (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE
);
CREATE TABLE rejected (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (image_id, tag_id)
);
INSERT INTO "rejected" VALUES(2,1);
CREATE TABLE roots (
    id   INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL
);
INSERT INTO "roots" VALUES(1,'/sample/pics');
CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO "settings" VALUES('vocab_seeded','1');
INSERT INTO "settings" VALUES('ocr_enabled','1');
CREATE TABLE tag_alias (
    name TEXT PRIMARY KEY,
    tag  TEXT NOT NULL
);
CREATE TABLE tags (
    id   INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);
INSERT INTO "tags" VALUES(1,'лято');
INSERT INTO "tags" VALUES(2,'ток');
CREATE TABLE text_rules (
    id    INTEGER PRIMARY KEY,
    words TEXT NOT NULL,
    tag   TEXT NOT NULL
);
CREATE TABLE vocab (
    tag     TEXT PRIMARY KEY,
    prompt  TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);
INSERT INTO "vocab" VALUES('куче','a photo of a dog',1);
CREATE INDEX idx_images_size ON images(size);
CREATE INDEX idx_image_tags_tag ON image_tags(tag_id);
COMMIT;
PRAGMA user_version = 3;
